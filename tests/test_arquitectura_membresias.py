"""Invariantes de arquitectura sobre membresías y shares de Teams (NEXUS-S3-05b1).

Reglas que este test vigila sobre todo `app/` mediante AST + regex:

1. **Nunca se borran (`inv-aa3bb2c7`)**:
   - Ningún camino de código hace `db.delete(...)` / `session.delete(...)` sobre
     un `TeamMember` o `TeamShare`, ni borrado masivo ORM
     (`query(TeamMember).delete()`, `query(TeamShare).delete()`), ni
     `sqlalchemy.delete(TeamMember|TeamShare)` / `.__table__.delete()`.
   - Ningún código o `text(...)` ejecuta `DELETE FROM team.members`,
     `DELETE FROM team.team_members` ni `DELETE FROM team.team_shares`.
   - Quitar, expulsar, vencer o depurar una membresía pasa por
     `TeamService.end_membership` (`ended_at`, `ended_reason`); un share se
     revoca pasando su `status` a `'revoked'`.

2. **Toda consulta a `TeamMember` / `team.members` dice qué membresías ve**:
   - En ORM (`db.query(...)`, `select(...)`, `db.get(TeamMember, ...)`), cada
     referencia a `TeamMember` (incluyendo `aliased(TeamMember)` y
     `TeamMember.__table__`) debe ir filtrada por `active_member_filter(...)` o
     `not_ended_filter(...)`.
   - En SQL crudo (`text(...)`, `exec_driver_sql(...)`, `op.execute(...)` o
     literales `SELECT ... FROM/JOIN team.members`), debe usar
     `ACTIVE_MEMBER_SQL(...)` o `NOT_ENDED_SQL(...)` de
     `app/services/team_membership_filters.py`.
   - Cualquier consulta sin filtro debe figurar en `CONSULTAS_SIN_FILTRO_PERMITIDAS`
     con una justificación explícita (historial ARCO, resolución del sharer en
     revocación, migraciones) y el conteo exacto de consultas sin filtro en esa
     función, para que no se cuele una segunda por accidente ni queden entradas
     muertas.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

RAIZ = Path(__file__).resolve().parents[1]
APP_DIR = RAIZ / "app"

MODELOS_PROHIBIDOS_BORRAR = frozenset({"TeamMember", "TeamShare"})
FILTROS_ORM = frozenset({"active_member_filter", "not_ended_filter"})
FILTROS_SQL = frozenset({"ACTIVE_MEMBER_SQL", "NOT_ENDED_SQL"})

# Métodos que devuelven instancias (o colecciones) de TeamMember / TeamShare.
FUNCIONES_QUE_DEVUELVEN_MIEMBRO_O_SHARE = frozenset(
    {
        "get_user_membership",
        "get_not_ended_membership",
        "require_membership",
        "require_role",
        "require_role_in_tenant",
        "get_member_or_404",
        "list_members",
        "update_member",
        "end_membership",
        "get_share_or_404",
        "create_share",
        "update_share",
        "list_shares",
        "_live_shares",
    }
)

# Nombres típicos de variable de sesión SQLAlchemy para el heurístico sin tipos.
NOMBRES_SESION = frozenset({"db", "session", "db_session", "sess"})
NOMBRES_MIEMBRO_O_SHARE = frozenset({"member", "team_member", "share", "team_share"})

# DELETE físico sobre team.members, team.team_members o team.team_shares.
SQL_DELETE_PROHIBIDO = re.compile(
    r"\bDELETE\s+FROM\s+(?:ONLY\s+)?"
    r'(?:"?team"?\s*\.\s*)?"?(?:members|team_members|team_shares)"?\b',
    re.IGNORECASE,
)

# Referencia a team.members (o team.team_members) en una cláusula FROM o JOIN.
SQL_CONSULTA_MEMBERS = re.compile(
    r'\b(?:FROM|JOIN)\s+(?:"?team"?\s*\.\s*)"?(?:members|team_members)"?\b',
    re.IGNORECASE,
)

# Literal SQL independiente que hace SELECT sobre team.members (fuera de text()).
SQL_SELECT_MEMBERS = re.compile(
    r"\bSELECT\b[\s\S]*?"
    r'\b(?:FROM|JOIN)\s+(?:"?team"?\s*\.\s*)"?(?:members|team_members)"?\b',
    re.IGNORECASE,
)

# Métodos encadenables en una consulta SQLAlchemy.
METODOS_FILTRO = frozenset({"filter", "where"})
METODOS_CONSULTA_SQL = frozenset({"text", "exec_driver_sql"})


@dataclass(frozen=True)
class ExcepcionConsulta:
    """Entrada de lista blanca con conteo exacto y justificación obligatoria."""

    consultas: int
    justificacion: str


# (ruta_relativa, nombre_de_funcion) -> ExcepcionConsulta.
# Cada entrada debe justificar por qué esa función consulta `TeamMember` o
# `team.members` sin `active_member_filter` / `not_ended_filter` (ni sus
# fragmentos SQL).
CONSULTAS_SIN_FILTRO_PERMITIDAS: dict[tuple[str, str], ExcepcionConsulta] = {
    (
        "app/services/session_revocation.py",
        "viewers_del_share",
    ): ExcepcionConsulta(
        consultas=1,
        justificacion=(
            "Resuelve el user_id del sharer por member_id (PK) durante "
            "before_flush/after_commit para excluirlo de los viewers a revocar; "
            "esa membresía puede estar ya terminada en el mismo flush "
            "(end_membership). La segunda consulta de la función, que obtiene "
            "los viewers, sí usa active_member_filter / not_ended_filter."
        ),
    ),
    (
        "app/services/session_revocation.py",
        "_revocar_shares_sin_derecho",
    ): ExcepcionConsulta(
        consultas=1,
        justificacion=(
            "NEXUS-S3-05b3: en before_flush une team_shares con team.members "
            "solo para resolver el user_id del sharer de cada share no "
            "revocado y evaluar si pierde el derecho sobre la unidad. No decide "
            "acceso de nadie: revocar el share de una membresía ya terminada "
            "es inofensivo, y dejarlo fuera dejaría un share vivo sin revocar."
        ),
    ),
    (
        "app/db/migrations/versions/049_membresias_terminadas.py",
        "comprobar_que_se_puede_revertir",
    ): ExcepcionConsulta(
        consultas=2,
        justificacion=(
            "Migración 049 (downgrade): inspecciona toda la tabla team.members "
            "(conteo de filas con ended_at IS NOT NULL y pares duplicados) para "
            "abortar el rollback antes de reactivar ex-miembros o perder "
            "historial ARCO."
        ),
    ),
}


@dataclass(frozen=True)
class Hallazgo:
    fichero: str
    funcion: str
    linea: int
    detalle: str

    def formatear(self) -> str:
        return f"{self.fichero}:{self.linea} (en {self.funcion}) — {self.detalle}"


@dataclass
class _Alcance:
    """Símbolos rastreados dentro de un módulo o función."""

    # Nombres que se refieren directamente a la clase TeamMember / TeamShare.
    clases_member: set[str]
    clases_share: set[str]
    # Nombres de alias o tablas de TeamMember / TeamShare (aliased(...), __table__).
    aliases_member: set[str]
    aliases_share: set[str]
    # Nombres locales de los predicados y fragmentos SQL.
    filtros_orm: set[str]
    filtros_sql: set[str]
    # Variables que apuntan a una instancia/colección de TeamMember o TeamShare.
    vars_instancia: dict[str, str]
    # Variables que apuntan a otro modelo conocido (evita falsos positivos).
    vars_otro_modelo: set[str]
    # Variables que guardan una query ORM de TeamMember o TeamShare.
    vars_query_prohibida: dict[str, str]
    # Variables que guardan un predicado ORM y qué refs de TeamMember satisfacen.
    vars_filtro_orm: dict[str, set[str]]
    # Variables que guardan expresiones de texto / SQL.
    vars_expr: dict[str, ast.AST]
    # Si el módulo o función importó TeamMember o TeamShare.
    importa_modelos: bool

    def copiar(self) -> _Alcance:
        return _Alcance(
            clases_member=set(self.clases_member),
            clases_share=set(self.clases_share),
            aliases_member=set(self.aliases_member),
            aliases_share=set(self.aliases_share),
            filtros_orm=set(self.filtros_orm),
            filtros_sql=set(self.filtros_sql),
            vars_instancia=dict(self.vars_instancia),
            vars_otro_modelo=set(self.vars_otro_modelo),
            vars_query_prohibida=dict(self.vars_query_prohibida),
            vars_filtro_orm={k: set(v) for k, v in self.vars_filtro_orm.items()},
            vars_expr=dict(self.vars_expr),
            importa_modelos=self.importa_modelos,
        )

    @property
    def refs_member(self) -> set[str]:
        return self.clases_member | self.aliases_member

    @property
    def refs_share(self) -> set[str]:
        return self.clases_share | self.aliases_share

    @property
    def refs_prohibidas(self) -> set[str]:
        return self.refs_member | self.refs_share


def _alcance_inicial() -> _Alcance:
    return _Alcance(
        clases_member={"TeamMember"},
        clases_share={"TeamShare"},
        aliases_member=set(),
        aliases_share=set(),
        filtros_orm=set(FILTROS_ORM),
        filtros_sql=set(FILTROS_SQL),
        vars_instancia={},
        vars_otro_modelo=set(),
        vars_query_prohibida={},
        vars_filtro_orm={},
        vars_expr={},
        importa_modelos=False,
    )


def _nombre_llamada(nodo: ast.Call) -> str | None:
    func = nodo.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _ids_en_anotacion(nodo: ast.AST | None) -> set[str]:
    if nodo is None:
        return set()
    nombres: set[str] = set()
    for n in ast.walk(nodo):
        if isinstance(n, ast.Name):
            nombres.add(n.id)
        elif isinstance(n, ast.Attribute):
            nombres.add(n.attr)
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            nombres.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", n.value))
    return nombres


def _docstrings(arbol: ast.AST) -> set[int]:
    """IDs de los nodos `ast.Constant` que son docstrings de módulo/clase/función."""
    ids: set[int] = set()
    for nodo in ast.walk(arbol):
        if isinstance(
            nodo, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            if (
                nodo.body
                and isinstance(nodo.body[0], ast.Expr)
                and isinstance(nodo.body[0].value, ast.Constant)
                and isinstance(nodo.body[0].value.value, str)
            ):
                ids.add(id(nodo.body[0].value))
    return ids


def _registrar_import(nodo: ast.Import | ast.ImportFrom, alcance: _Alcance) -> None:
    if isinstance(nodo, ast.ImportFrom):
        for alias in nodo.names:
            local = alias.asname or alias.name
            if alias.name == "TeamMember":
                alcance.clases_member.add(local)
                alcance.importa_modelos = True
            elif alias.name == "TeamShare":
                alcance.clases_share.add(local)
                alcance.importa_modelos = True
            elif alias.name in FILTROS_ORM:
                alcance.filtros_orm.add(local)
            elif alias.name in FILTROS_SQL:
                alcance.filtros_sql.add(local)
    elif isinstance(nodo, ast.Import):
        for alias in nodo.names:
            if "team" in alias.name:
                alcance.importa_modelos = True


def _es_aliased_de(expr: ast.AST, refs: set[str]) -> bool:
    return (
        isinstance(expr, ast.Call)
        and _nombre_llamada(expr) == "aliased"
        and bool(expr.args)
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id in refs
    )


def _es_tabla_de(expr: ast.AST, refs: set[str], nombre_tabla: str) -> bool:
    if (
        isinstance(expr, ast.Attribute)
        and expr.attr == "__table__"
        and isinstance(expr.value, ast.Name)
        and expr.value.id in refs
    ):
        return True
    if isinstance(expr, ast.Call) and _nombre_llamada(expr) == "Table":
        if (
            expr.args
            and isinstance(expr.args[0], ast.Constant)
            and expr.args[0].value == nombre_tabla
        ):
            return True
    return False


def _modelo_de_cadena_query(nodo: ast.AST, alcance: _Alcance) -> str | None:
    """Si `nodo` es `x.query(TeamMember|TeamShare, ...)`, devuelve el modelo."""
    actual: ast.AST = nodo
    while isinstance(actual, (ast.Call, ast.Attribute)):
        if (
            isinstance(actual, ast.Call)
            and isinstance(actual.func, ast.Attribute)
            and actual.func.attr == "query"
            and actual.args
        ):
            primero = actual.args[0]
            if isinstance(primero, ast.Name):
                if primero.id in alcance.refs_member:
                    return "TeamMember"
                if primero.id in alcance.refs_share:
                    return "TeamShare"
            elif isinstance(primero, ast.Attribute) and isinstance(
                primero.value, ast.Name
            ):
                if primero.value.id in alcance.refs_member:
                    return "TeamMember"
                if primero.value.id in alcance.refs_share:
                    return "TeamShare"
        actual = actual.func if isinstance(actual, ast.Call) else actual.value
    return None


def _inferir_modelo_de_expr(expr: ast.AST, alcance: _Alcance) -> str | None:
    """Si `expr` produce una instancia/lista de `TeamMember` o `TeamShare`."""
    if isinstance(expr, ast.Name):
        return alcance.vars_instancia.get(expr.id)

    if isinstance(expr, ast.Call):
        nombre = _nombre_llamada(expr)
        if nombre in alcance.clases_member:
            return "TeamMember"
        if nombre in alcance.clases_share:
            return "TeamShare"
        if nombre == "get" and expr.args and isinstance(expr.args[0], ast.Name):
            if expr.args[0].id in alcance.refs_member:
                return "TeamMember"
            if expr.args[0].id in alcance.refs_share:
                return "TeamShare"
        modelo_q = _modelo_de_cadena_query(expr, alcance)
        if modelo_q is not None:
            return modelo_q
        if nombre in FUNCIONES_QUE_DEVUELVEN_MIEMBRO_O_SHARE:
            return "TeamShare" if "share" in nombre else "TeamMember"
        if nombre in {"scalar", "scalars", "scalar_one", "scalar_one_or_none"}:
            for arg in expr.args:
                m = _inferir_modelo_de_select(arg, alcance)
                if m:
                    return m
            if isinstance(expr.func, ast.Attribute):
                return _inferir_modelo_de_expr(expr.func.value, alcance)
        if nombre == "execute" and expr.args:
            return _inferir_modelo_de_select(expr.args[0], alcance)
        if nombre in {"first", "one", "one_or_none", "all"} and isinstance(
            expr.func, ast.Attribute
        ):
            return _inferir_modelo_de_expr(expr.func.value, alcance)

    if isinstance(expr, ast.Attribute) and alcance.importa_modelos:
        if expr.attr == "members":
            return "TeamMember"
        if expr.attr == "shares":
            return "TeamShare"

    return None


def _inferir_modelo_de_select(expr: ast.AST, alcance: _Alcance) -> str | None:
    actual: ast.AST = expr
    while isinstance(actual, (ast.Call, ast.Attribute)):
        if (
            isinstance(actual, ast.Call)
            and _nombre_llamada(actual) == "select"
            and actual.args
        ):
            primero = actual.args[0]
            if isinstance(primero, ast.Name):
                if primero.id in alcance.refs_member:
                    return "TeamMember"
                if primero.id in alcance.refs_share:
                    return "TeamShare"
        actual = actual.func if isinstance(actual, ast.Call) else actual.value
    return None


def _satisfechos_por_expr(expr: ast.AST, alcance: _Alcance) -> set[str]:
    """Qué referencias a `TeamMember` (clase o alias) satisface un predicado ORM.

    - `active_member_filter()` / `not_ended_filter()` satisfacen `TeamMember`
      (y sus alias de importación directa).
    - `active_member_filter(alias, ...)` / `not_ended_filter(alias)` satisfacen
      `alias`.
    - `and_(a, b)` satisface la unión de sus argumentos.
    - `a if cond else b` satisface la intersección de ambas ramas.
    - `or_(...)`, `~(...)` y `not_(...)` no satisfacen nada.
    """
    if isinstance(expr, ast.Call):
        nombre = _nombre_llamada(expr)
        if nombre in alcance.filtros_orm:
            objetivo = None
            if expr.args:
                objetivo = expr.args[0]
            else:
                for kw in expr.keywords:
                    if kw.arg == "model":
                        objetivo = kw.value
                        break
            if objetivo is None:
                return set(alcance.clases_member)
            if isinstance(objetivo, ast.Name):
                if objetivo.id in alcance.clases_member:
                    return set(alcance.clases_member)
                return {objetivo.id}
            if isinstance(objetivo, ast.Attribute) and objetivo.attr == "__table__":
                if (
                    isinstance(objetivo.value, ast.Name)
                    and objetivo.value.id in alcance.clases_member
                ):
                    return set(alcance.clases_member)
            return set()
        if nombre == "and_":
            res: set[str] = set()
            for arg in expr.args:
                res |= _satisfechos_por_expr(arg, alcance)
            return res
        return set()

    if isinstance(expr, ast.IfExp):
        return _satisfechos_por_expr(expr.body, alcance) & _satisfechos_por_expr(
            expr.orelse, alcance
        )

    if isinstance(expr, ast.Name):
        return set(alcance.vars_filtro_orm.get(expr.id, ()))

    return set()


def _registrar_asignacion(
    objetivo: ast.AST,
    valor: ast.AST | None,
    anotacion: ast.AST | None,
    alcance: _Alcance,
) -> None:
    if isinstance(objetivo, ast.Name):
        nombre = objetivo.id
        if anotacion is not None:
            ids = _ids_en_anotacion(anotacion)
            if ids & alcance.clases_member:
                alcance.vars_instancia[nombre] = "TeamMember"
                alcance.vars_otro_modelo.discard(nombre)
            elif ids & alcance.clases_share:
                alcance.vars_instancia[nombre] = "TeamShare"
                alcance.vars_otro_modelo.discard(nombre)
            elif ids:
                alcance.vars_otro_modelo.add(nombre)
                alcance.vars_instancia.pop(nombre, None)

        if valor is None:
            return

        alcance.vars_expr[nombre] = valor

        if _es_aliased_de(valor, alcance.refs_member) or _es_tabla_de(
            valor, alcance.refs_member, "members"
        ):
            alcance.aliases_member.add(nombre)
            return
        if _es_aliased_de(valor, alcance.refs_share) or _es_tabla_de(
            valor, alcance.refs_share, "team_shares"
        ):
            alcance.aliases_share.add(nombre)
            return

        sat = _satisfechos_por_expr(valor, alcance)
        if sat:
            alcance.vars_filtro_orm[nombre] = sat
        else:
            alcance.vars_filtro_orm.pop(nombre, None)

        modelo_q = _modelo_de_cadena_query(valor, alcance)
        if modelo_q is not None and not (
            isinstance(valor, ast.Call)
            and _nombre_llamada(valor)
            in {"all", "first", "one", "one_or_none", "count", "scalar"}
        ):
            alcance.vars_query_prohibida[nombre] = modelo_q

        if nombre not in alcance.vars_instancia:
            inferido = _inferir_modelo_de_expr(valor, alcance)
            if inferido is not None:
                alcance.vars_instancia[nombre] = inferido
                alcance.vars_otro_modelo.discard(nombre)
    elif isinstance(objetivo, (ast.Tuple, ast.List)) and valor is not None:
        # Ej: `for share, member in db.query(TeamShare, TeamMember)...`
        # o `member, team = TeamInviteService.accept_invite(...)`
        if isinstance(valor, ast.Call):
            modelo_q = _modelo_de_cadena_query(valor, alcance)
            if modelo_q is not None:
                # Extrae los argumentos de query(...) para mapear por posición.
                raiz = _raiz_query(valor)
                if raiz is not None and _nombre_llamada(raiz) == "query":
                    for elem, arg in zip(objetivo.elts, raiz.args, strict=False):
                        if isinstance(elem, ast.Name) and isinstance(arg, ast.Name):
                            if arg.id in alcance.refs_member:
                                alcance.vars_instancia[elem.id] = "TeamMember"
                            elif arg.id in alcance.refs_share:
                                alcance.vars_instancia[elem.id] = "TeamShare"


def _recolectar_alcance_bloque(
    sentencias: Iterable[ast.stmt], alcance: _Alcance
) -> None:
    """Recorre sentencias dentro del mismo ámbito (sin bajar a funciones anidadas)."""
    for stmt in sentencias:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            _registrar_import(stmt, alcance)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                _registrar_asignacion(target, stmt.value, None, alcance)
        elif isinstance(stmt, ast.AnnAssign):
            _registrar_asignacion(stmt.target, stmt.value, stmt.annotation, alcance)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            if isinstance(stmt.target, ast.Name):
                m = _inferir_modelo_de_expr(stmt.iter, alcance)
                if m is not None:
                    alcance.vars_instancia[stmt.target.id] = m
            elif isinstance(stmt.target, (ast.Tuple, ast.List)):
                _registrar_asignacion(stmt.target, stmt.iter, None, alcance)
            _recolectar_alcance_bloque(stmt.body, alcance)
            _recolectar_alcance_bloque(stmt.orelse, alcance)
        elif isinstance(stmt, ast.With) or isinstance(stmt, ast.AsyncWith):
            _recolectar_alcance_bloque(stmt.body, alcance)
        elif isinstance(stmt, ast.If):
            _recolectar_alcance_bloque(stmt.body, alcance)
            _recolectar_alcance_bloque(stmt.orelse, alcance)
        elif isinstance(stmt, ast.Try):
            _recolectar_alcance_bloque(stmt.body, alcance)
            for h in stmt.handlers:
                _recolectar_alcance_bloque(h.body, alcance)
            _recolectar_alcance_bloque(stmt.orelse, alcance)
            _recolectar_alcance_bloque(stmt.finalbody, alcance)


def _registrar_parametros(
    func: ast.FunctionDef | ast.AsyncFunctionDef, alcance: _Alcance
) -> None:
    todos = (
        list(func.args.posonlyargs) + list(func.args.args) + list(func.args.kwonlyargs)
    )
    if func.args.vararg:
        todos.append(func.args.vararg)
    if func.args.kwarg:
        todos.append(func.args.kwarg)
    for arg in todos:
        if arg.annotation is None:
            continue
        ids = _ids_en_anotacion(arg.annotation)
        if ids & alcance.clases_member:
            alcance.vars_instancia[arg.arg] = "TeamMember"
        elif ids & alcance.clases_share:
            alcance.vars_instancia[arg.arg] = "TeamShare"
        elif ids:
            alcance.vars_otro_modelo.add(arg.arg)


# ─────────────────────────────────────────────────────────────────────
# Parte (a): Prohibición de DELETE sobre TeamMember / TeamShare
# ─────────────────────────────────────────────────────────────────────


def _es_receptor_sesion(expr: ast.AST) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in NOMBRES_SESION
    if isinstance(expr, ast.Attribute):
        return expr.attr in NOMBRES_SESION
    return False


def _es_nombre_miembro_o_share(nombre: str) -> bool:
    return (
        nombre in NOMBRES_MIEMBRO_O_SHARE
        or nombre.endswith("_member")
        or nombre.endswith("_share")
    )


def _extraer_texto_y_filtro_sql(
    expr: ast.AST,
    alcance: _Alcance,
    visitados: set[str] | None = None,
) -> tuple[str, bool, set[int]]:
    """Extrae el texto estático de una expresión SQL, si usa ACTIVE_MEMBER_SQL/
    NOT_ENDED_SQL y los IDs de nodos string consumidos."""
    if visitados is None:
        visitados = set()

    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value, False, {id(expr)}

    if isinstance(expr, ast.JoinedStr):
        partes: list[str] = []
        usa_filtro = False
        consumidos: set[int] = {id(expr)}
        for val in expr.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                partes.append(val.value)
                consumidos.add(id(val))
            elif isinstance(val, ast.FormattedValue):
                txt, f, c = _extraer_texto_y_filtro_sql(
                    val.value, alcance, set(visitados)
                )
                partes.append(txt if txt else " ")
                usa_filtro = usa_filtro or f
                consumidos |= c
        return "".join(partes), usa_filtro, consumidos

    if isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Add, ast.Mod)):
        t1, f1, c1 = _extraer_texto_y_filtro_sql(expr.left, alcance, set(visitados))
        t2, f2, c2 = _extraer_texto_y_filtro_sql(expr.right, alcance, set(visitados))
        sep = " " if isinstance(expr.op, ast.Mod) else ""
        return t1 + sep + t2, (f1 or f2), (c1 | c2)

    if isinstance(expr, ast.Tuple):
        partes = []
        usa_filtro = False
        consumidos = set()
        for elem in expr.elts:
            t, f, c = _extraer_texto_y_filtro_sql(elem, alcance, set(visitados))
            partes.append(t)
            usa_filtro = usa_filtro or f
            consumidos |= c
        return " ".join(partes), usa_filtro, consumidos

    if isinstance(expr, ast.Call):
        nombre = _nombre_llamada(expr)
        if nombre in alcance.filtros_sql:
            return " ", True, set()
        if nombre == "format" and isinstance(expr.func, ast.Attribute):
            t_base, f_base, c_base = _extraer_texto_y_filtro_sql(
                expr.func.value, alcance, set(visitados)
            )
            usa_filtro = f_base
            consumidos = set(c_base)
            for arg in expr.args:
                _, f, c = _extraer_texto_y_filtro_sql(arg, alcance, set(visitados))
                usa_filtro = usa_filtro or f
                consumidos |= c
            for kw in expr.keywords:
                _, f, c = _extraer_texto_y_filtro_sql(kw.value, alcance, set(visitados))
                usa_filtro = usa_filtro or f
                consumidos |= c
            return t_base, usa_filtro, consumidos
        if nombre == "join" and isinstance(expr.func, ast.Attribute) and expr.args:
            t_sep, f_sep, c_sep = _extraer_texto_y_filtro_sql(
                expr.func.value, alcance, set(visitados)
            )
            arg = expr.args[0]
            if isinstance(arg, (ast.List, ast.Tuple)):
                partes = []
                usa_filtro = f_sep
                consumidos = set(c_sep)
                for elem in arg.elts:
                    t, f, c = _extraer_texto_y_filtro_sql(elem, alcance, set(visitados))
                    partes.append(t)
                    usa_filtro = usa_filtro or f
                    consumidos |= c
                return t_sep.join(partes), usa_filtro, consumidos

    if isinstance(expr, ast.IfExp):
        t1, f1, c1 = _extraer_texto_y_filtro_sql(expr.body, alcance, set(visitados))
        t2, f2, c2 = _extraer_texto_y_filtro_sql(expr.orelse, alcance, set(visitados))
        # Ambas ramas deben aplicar el filtro SQL para considerarlo presente.
        return f"{t1} {t2}", (f1 and f2), (c1 | c2)

    if isinstance(expr, ast.Name):
        if expr.id in alcance.filtros_sql:
            return " ", True, set()
        if expr.id in alcance.vars_expr and expr.id not in visitados:
            visitados.add(expr.id)
            return _extraer_texto_y_filtro_sql(
                alcance.vars_expr[expr.id], alcance, visitados
            )

    return "", False, set()


def _detectar_deletes_en_nodos(
    fichero: str,
    funcion: str,
    nodos: Iterable[ast.AST],
    alcance: _Alcance,
    docstrings: set[int],
) -> list[Hallazgo]:
    nodos_lista = list(nodos)
    hallazgos: list[Hallazgo] = []
    vistas: set[tuple[int, str]] = set()
    strings_consumidos: set[int] = set()

    def agregar(linea: int, detalle: str) -> None:
        clave = (linea, detalle)
        if clave not in vistas:
            vistas.add(clave)
            hallazgos.append(Hallazgo(fichero, funcion, linea, detalle))

    # Primera pasada: llamadas (`delete`, `.delete`, `text`, `exec_driver_sql`, `op.execute`).
    for nodo in nodos_lista:
        if not isinstance(nodo, ast.Call):
            continue
        nombre = _nombre_llamada(nodo)
        func = nodo.func

        # 1) delete(TeamMember|TeamShare) / sa.delete(TeamMember.__table__)
        if nombre == "delete" and (
            isinstance(func, ast.Name)
            or (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in {"sa", "sqlalchemy"}
            )
        ):
            if nodo.args:
                arg0 = nodo.args[0]
                if isinstance(arg0, ast.Name) and arg0.id in alcance.refs_prohibidas:
                    agregar(nodo.lineno, f"delete({arg0.id})")
                elif (
                    isinstance(arg0, ast.Attribute)
                    and arg0.attr == "__table__"
                    and isinstance(arg0.value, ast.Name)
                    and arg0.value.id in alcance.refs_prohibidas
                ):
                    agregar(nodo.lineno, f"delete({arg0.value.id}.__table__)")

        # 2) <algo>.delete(...)
        elif isinstance(func, ast.Attribute) and func.attr == "delete":
            receptor = func.value

            # 2a) query(TeamMember|TeamShare)...delete()
            modelo_q = _modelo_de_cadena_query(receptor, alcance)
            if modelo_q is not None:
                agregar(nodo.lineno, f"query({modelo_q}).delete()")
                continue

            # 2b) q.delete() donde q era query(TeamMember|TeamShare)
            if (
                isinstance(receptor, ast.Name)
                and receptor.id in alcance.vars_query_prohibida
            ):
                agregar(
                    nodo.lineno,
                    f"{receptor.id}.delete() sobre "
                    f"{alcance.vars_query_prohibida[receptor.id]}",
                )
                continue

            # 2c) TeamMember.__table__.delete() / miembros.delete()
            if (
                isinstance(receptor, ast.Attribute)
                and receptor.attr == "__table__"
                and isinstance(receptor.value, ast.Name)
                and receptor.value.id in alcance.refs_prohibidas
            ):
                agregar(nodo.lineno, f"{receptor.value.id}.__table__.delete()")
                continue
            if isinstance(receptor, ast.Name) and receptor.id in (
                alcance.aliases_member | alcance.aliases_share
            ):
                agregar(nodo.lineno, f"{receptor.id}.delete()")
                continue

            # 2d) db.delete(obj) / session.delete(obj)
            if nodo.args:
                arg0 = nodo.args[0]
                modelo = _inferir_modelo_de_expr(arg0, alcance)
                if modelo is not None:
                    agregar(nodo.lineno, f"db/session.delete({modelo})")
                    continue
                # Heurístico para parámetros sin anotación de tipo en módulos
                # que importan TeamMember/TeamShare.
                if (
                    alcance.importa_modelos
                    and _es_receptor_sesion(receptor)
                    and isinstance(arg0, ast.Name)
                    and arg0.id not in alcance.vars_otro_modelo
                    and _es_nombre_miembro_o_share(arg0.id)
                ):
                    agregar(
                        nodo.lineno,
                        f"db/session.delete({arg0.id}) sin tipo en módulo de teams",
                    )

        # 3) text(...) / exec_driver_sql(...) / op.execute(...) con DELETE FROM
        if (
            nombre in METODOS_CONSULTA_SQL
            or (
                nombre == "execute"
                and isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "op"
            )
        ) and nodo.args:
            texto, _, consumidos = _extraer_texto_y_filtro_sql(nodo.args[0], alcance)
            strings_consumidos |= consumidos
            if SQL_DELETE_PROHIBIDO.search(texto):
                agregar(nodo.lineno, f"SQL DELETE prohibido en {nombre}(...)")

    # Segunda pasada: f-strings fuera de text(...)/op.execute(...)
    for nodo in nodos_lista:
        if isinstance(nodo, ast.JoinedStr) and id(nodo) not in strings_consumidos:
            texto, _, consumidos = _extraer_texto_y_filtro_sql(nodo, alcance)
            strings_consumidos |= consumidos
            if SQL_DELETE_PROHIBIDO.search(texto):
                agregar(nodo.lineno, "SQL DELETE prohibido en f-string")

    # Tercera pasada: literales de texto fuera de docstrings, text(...) y f-strings.
    for nodo in nodos_lista:
        if (
            isinstance(nodo, ast.Constant)
            and isinstance(nodo.value, str)
            and id(nodo) not in docstrings
            and id(nodo) not in strings_consumidos
            and SQL_DELETE_PROHIBIDO.search(nodo.value)
        ):
            agregar(nodo.lineno, "SQL DELETE prohibido en literal de texto")

    return hallazgos


# ─────────────────────────────────────────────────────────────────────
# Parte (b): Consultas a TeamMember o team.members sin filtro canónico
# ─────────────────────────────────────────────────────────────────────


def _es_raiz_query_orm(nodo: ast.AST, alcance: _Alcance) -> bool:
    if not isinstance(nodo, ast.Call):
        return False
    nombre = _nombre_llamada(nodo)
    if nombre == "query" and isinstance(nodo.func, ast.Attribute):
        return True
    if nombre == "select" and (
        isinstance(nodo.func, ast.Name)
        or (
            isinstance(nodo.func, ast.Attribute)
            and isinstance(nodo.func.value, ast.Name)
            and nodo.func.value.id in {"sa", "sqlalchemy"}
        )
    ):
        return True
    if (
        nombre == "get"
        and isinstance(nodo.func, ast.Attribute)
        and nodo.args
        and isinstance(nodo.args[0], ast.Name)
        and nodo.args[0].id in alcance.refs_member
    ):
        return True
    return False


def _raiz_query(nodo: ast.AST) -> ast.Call | None:
    actual: ast.AST = nodo
    ultimo_call: ast.Call | None = None
    while isinstance(actual, (ast.Call, ast.Attribute)):
        if isinstance(actual, ast.Call):
            ultimo_call = actual
            actual = actual.func
        else:
            actual = actual.value
    return ultimo_call


def _construir_padres(nodos_raiz: Iterable[ast.AST]) -> dict[int, ast.AST]:
    padres: dict[int, ast.AST] = {}
    pila = list(nodos_raiz)
    while pila:
        actual = pila.pop()
        for hijo in ast.iter_child_nodes(actual):
            if isinstance(hijo, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            padres[id(hijo)] = actual
            pila.append(hijo)
    return padres


def _subir_cadena_call(nodo: ast.Call, padres: dict[int, ast.AST]) -> ast.Call:
    """Sube de `db.query(...)` al final de la cadena `db.query(...).filter(...).all()`."""
    actual: ast.Call = nodo
    while True:
        padre = padres.get(id(actual))
        if isinstance(padre, ast.Attribute) and padre.value is actual:
            abuelo = padres.get(id(padre))
            if isinstance(abuelo, ast.Call) and abuelo.func is padre:
                actual = abuelo
                continue
        break
    return actual


def _iterar_sin_subconsultas(
    nodo: ast.AST,
    alcance: _Alcance,
    raiz_actual: ast.Call,
) -> Iterable[ast.AST]:
    """Recorre los nodos de una cadena ORM sin entrar en subconsultas anidadas."""
    pila = [nodo]
    while pila:
        actual = pila.pop()
        if actual is not raiz_actual and _es_raiz_query_orm(actual, alcance):
            continue
        yield actual
        for hijo in ast.iter_child_nodes(actual):
            if isinstance(hijo, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            pila.append(hijo)


def _llamadas_en_cadena(cadena: ast.Call) -> list[ast.Call]:
    llamadas: list[ast.Call] = []
    actual: ast.AST = cadena
    while isinstance(actual, (ast.Call, ast.Attribute)):
        if isinstance(actual, ast.Call):
            llamadas.append(actual)
            actual = actual.func
        else:
            actual = actual.value
    llamadas.reverse()
    return llamadas


def _filtros_incondicionales_sobre_var(
    nombre_var: str,
    sentencias: list[ast.stmt],
    desde_indice: int,
    alcance: _Alcance,
) -> set[str]:
    """Recoge filtros aplicados incondicionalmente con `q = q.filter(...)`."""
    satisfechos: set[str] = set()
    for stmt in sentencias[desde_indice + 1 :]:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            t = stmt.targets[0]
            if isinstance(t, ast.Name) and t.id == nombre_var:
                if _es_raiz_query_orm(stmt.value, alcance):
                    break
                if isinstance(stmt.value, ast.Call):
                    for call in _llamadas_en_cadena(stmt.value):
                        if _nombre_llamada(call) in METODOS_FILTRO:
                            for arg in call.args:
                                satisfechos |= _satisfechos_por_expr(arg, alcance)
    return satisfechos


def _detectar_consultas_sin_filtro_en_ambito(
    fichero: str,
    funcion: str,
    sentencias: list[ast.stmt],
    alcance: _Alcance,
    docstrings: set[int],
) -> list[Hallazgo]:
    hallazgos: list[Hallazgo] = []
    nodos_ambito = list(_nodos_del_ambito(sentencias))
    padres = _construir_padres(sentencias)

    # Mapa: id(cadena_call) -> (nombre_var, lista_de_sentencias, indice) si se asignó.
    asignaciones_top: dict[int, tuple[str, list[ast.stmt], int]] = {}
    for bloque in _bloques_de_sentencias(sentencias):
        for idx, stmt in enumerate(bloque):
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                asignaciones_top[id(stmt.value)] = (stmt.targets[0].id, bloque, idx)
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.value is not None
            ):
                asignaciones_top[id(stmt.value)] = (stmt.target.id, bloque, idx)

    # 1) Consultas ORM (`db.query(...)`, `select(...)`, `db.get(TeamMember, ...)`).
    cadenas_vistas: set[int] = set()
    for nodo in nodos_ambito:
        if not _es_raiz_query_orm(nodo, alcance):
            continue
        assert isinstance(nodo, ast.Call)
        cadena = _subir_cadena_call(nodo, padres)
        if id(cadena) in cadenas_vistas:
            continue
        cadenas_vistas.add(id(cadena))

        # Referencias a TeamMember (clase o alias) dentro de esta cadena.
        referenciados: set[str] = set()
        for sub in _iterar_sin_subconsultas(cadena, alcance, nodo):
            if isinstance(sub, ast.Name) and sub.id in alcance.refs_member:
                referenciados.add(sub.id)
        if not referenciados:
            continue

        # Normalizar alias de importación directa de TeamMember a una sola clave.
        objetivos: set[str] = set()
        for ref in referenciados:
            if ref in alcance.clases_member:
                objetivos.add("TeamMember")
            else:
                objetivos.add(ref)

        satisfechos: set[str] = set()
        for call in _llamadas_en_cadena(cadena):
            if _nombre_llamada(call) in METODOS_FILTRO:
                for arg in call.args:
                    satisfechos |= _satisfechos_por_expr(arg, alcance)

        if id(cadena) in asignaciones_top:
            var_name, bloque, idx = asignaciones_top[id(cadena)]
            satisfechos |= _filtros_incondicionales_sobre_var(
                var_name, bloque, idx, alcance
            )

        satisfechos_norm = {
            "TeamMember" if s in alcance.clases_member else s for s in satisfechos
        }
        faltantes = sorted(objetivos - satisfechos_norm)
        if faltantes:
            etiqueta = ", ".join(faltantes)
            hallazgos.append(
                Hallazgo(
                    fichero=fichero,
                    funcion=funcion,
                    linea=nodo.lineno,
                    detalle=(
                        f"consulta ORM a TeamMember ({etiqueta}) sin "
                        "active_member_filter/not_ended_filter"
                    ),
                )
            )

    # 2) Consultas SQL en `text(...)`, `exec_driver_sql(...)` y `op.execute(...)`.
    strings_consumidos: set[int] = set()
    for nodo in nodos_ambito:
        if not isinstance(nodo, ast.Call):
            continue
        nombre = _nombre_llamada(nodo)
        es_op_execute = (
            nombre == "execute"
            and isinstance(nodo.func, ast.Attribute)
            and isinstance(nodo.func.value, ast.Name)
            and nodo.func.value.id == "op"
        )
        if (nombre in METODOS_CONSULTA_SQL or es_op_execute) and nodo.args:
            texto, usa_filtro, consumidos = _extraer_texto_y_filtro_sql(
                nodo.args[0], alcance
            )
            strings_consumidos |= consumidos
            if SQL_CONSULTA_MEMBERS.search(texto) and not usa_filtro:
                hallazgos.append(
                    Hallazgo(
                        fichero=fichero,
                        funcion=funcion,
                        linea=nodo.lineno,
                        detalle=(
                            f"consulta SQL en {nombre}(...) sobre team.members sin "
                            "ACTIVE_MEMBER_SQL/NOT_ENDED_SQL"
                        ),
                    )
                )

    # 3) Literales / f-strings SELECT sobre team.members fuera de text(...).
    for nodo in nodos_ambito:
        if id(nodo) in strings_consumidos or id(nodo) in docstrings:
            continue
        if isinstance(nodo, ast.JoinedStr):
            texto, usa_filtro, consumidos = _extraer_texto_y_filtro_sql(nodo, alcance)
            strings_consumidos |= consumidos
            if SQL_SELECT_MEMBERS.search(texto) and not usa_filtro:
                hallazgos.append(
                    Hallazgo(
                        fichero=fichero,
                        funcion=funcion,
                        linea=nodo.lineno,
                        detalle=(
                            "consulta SQL (f-string) sobre team.members sin "
                            "ACTIVE_MEMBER_SQL/NOT_ENDED_SQL"
                        ),
                    )
                )
        elif isinstance(nodo, ast.Constant) and isinstance(nodo.value, str):
            if SQL_SELECT_MEMBERS.search(nodo.value):
                hallazgos.append(
                    Hallazgo(
                        fichero=fichero,
                        funcion=funcion,
                        linea=nodo.lineno,
                        detalle=(
                            "consulta SQL literal sobre team.members sin "
                            "ACTIVE_MEMBER_SQL/NOT_ENDED_SQL"
                        ),
                    )
                )

    return hallazgos


def _nodos_del_ambito(sentencias: Iterable[ast.stmt]) -> Iterable[ast.AST]:
    """Recorre todos los nodos de un ámbito sin descender a clases/funciones."""
    pila: list[ast.AST] = list(sentencias)
    while pila:
        actual = pila.pop()
        if isinstance(actual, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield actual
        pila.extend(ast.iter_child_nodes(actual))


def _bloques_de_sentencias(sentencias: list[ast.stmt]) -> Iterable[list[ast.stmt]]:
    yield sentencias
    for stmt in sentencias:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for attr in ("body", "orelse", "finalbody"):
            sub = getattr(stmt, attr, None)
            if isinstance(sub, list) and sub:
                yield from _bloques_de_sentencias(sub)
        if isinstance(stmt, ast.Try):
            for h in stmt.handlers:
                yield from _bloques_de_sentencias(h.body)


def _analizar_fuente(
    fichero: str, fuente: str
) -> tuple[list[Hallazgo], list[Hallazgo]]:
    """Analiza un módulo Python y devuelve `(deletes, consultas_sin_filtro)`."""
    arbol = ast.parse(fuente, filename=fichero)
    docstrings = _docstrings(arbol)

    alcance_modulo = _alcance_inicial()
    _recolectar_alcance_bloque(arbol.body, alcance_modulo)

    deletes: list[Hallazgo] = []
    consultas: list[Hallazgo] = []

    def visitar_cuerpo(
        sentencias: list[ast.stmt], funcion: str, alcance: _Alcance
    ) -> None:
        nodos = list(_nodos_del_ambito(sentencias))
        deletes.extend(
            _detectar_deletes_en_nodos(fichero, funcion, nodos, alcance, docstrings)
        )
        consultas.extend(
            _detectar_consultas_sin_filtro_en_ambito(
                fichero, funcion, sentencias, alcance, docstrings
            )
        )
        # Descender a clases y funciones anidadas con copia del alcance actual.
        for stmt in _iterar_definiciones_directas(sentencias):
            if isinstance(stmt, ast.ClassDef):
                alcance_clase = alcance.copiar()
                _recolectar_alcance_bloque(stmt.body, alcance_clase)
                visitar_cuerpo(stmt.body, f"<clase {stmt.name}>", alcance_clase)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                alcance_fn = alcance.copiar()
                _registrar_parametros(stmt, alcance_fn)
                _recolectar_alcance_bloque(stmt.body, alcance_fn)
                visitar_cuerpo(stmt.body, stmt.name, alcance_fn)

    visitar_cuerpo(arbol.body, "<modulo>", alcance_modulo)
    return deletes, consultas


def _iterar_definiciones_directas(
    sentencias: Iterable[ast.stmt],
) -> Iterable[ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef]:
    for stmt in sentencias:
        if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            yield stmt
        else:
            for attr in ("body", "orelse", "finalbody"):
                sub = getattr(stmt, attr, None)
                if isinstance(sub, list):
                    yield from _iterar_definiciones_directas(sub)
            if isinstance(stmt, ast.Try):
                for h in stmt.handlers:
                    yield from _iterar_definiciones_directas(h.body)


def _escanear_app() -> tuple[list[Hallazgo], list[Hallazgo]]:
    deletes: list[Hallazgo] = []
    consultas: list[Hallazgo] = []
    for ruta in sorted(APP_DIR.rglob("*.py")):
        relativa = ruta.relative_to(RAIZ).as_posix()
        d, c = _analizar_fuente(relativa, ruta.read_text(encoding="utf-8"))
        deletes.extend(d)
        consultas.extend(c)
    return deletes, consultas


# ─────────────────────────────────────────────────────────────────────
# Tests sobre el código real en app/
# ─────────────────────────────────────────────────────────────────────


def test_ningun_codigo_borra_membresias_ni_shares():
    """Regla (a): prohibido `db.delete`/`session.delete` sobre TeamMember/TeamShare,
    borrado masivo ORM/Core y `DELETE FROM team.members`/`team.team_shares`."""
    deletes, _ = _escanear_app()
    assert deletes == [], (
        "Las membresías y los shares nunca se borran (inv-aa3bb2c7); usa "
        "TeamService.end_membership() o revoca el share con status='revoked':\n"
        + "\n".join(h.formatear() for h in deletes)
    )


def test_toda_consulta_a_membresias_usa_filtro_o_esta_en_lista_blanca():
    """Regla (b): toda consulta ORM o SQL (`text(...)`) a `TeamMember` o
    `team.members` fuera de `CONSULTAS_SIN_FILTRO_PERMITIDAS` debe usar
    `active_member_filter`/`not_ended_filter` (o `ACTIVE_MEMBER_SQL`/`NOT_ENDED_SQL`).
    """
    _, consultas = _escanear_app()
    fuera = [
        h
        for h in consultas
        if (h.fichero, h.funcion) not in CONSULTAS_SIN_FILTRO_PERMITIDAS
    ]
    assert fuera == [], (
        "Consultas a TeamMember / team.members sin active_member_filter / "
        "not_ended_filter (ni ACTIVE_MEMBER_SQL / NOT_ENDED_SQL) y fuera de "
        "la lista blanca:\n" + "\n".join(h.formatear() for h in fuera)
    )


def test_la_lista_blanca_tiene_justificacion_y_coincide_con_el_codigo():
    """Cada entrada de la lista blanca tiene justificación real y su conteo
    exacto coincide con `app/`: no se cuelan consultas extra en funciones
    permitidas ni quedan entradas obsoletas."""
    for clave, exc in CONSULTAS_SIN_FILTRO_PERMITIDAS.items():
        assert exc.consultas > 0, f"Conteo inválido en lista blanca para {clave}"
        assert (
            len(exc.justificacion.strip()) >= 15
        ), f"Falta justificación explícita en lista blanca para {clave}"

    _, consultas = _escanear_app()
    conteo_real: dict[tuple[str, str], int] = {}
    for h in consultas:
        clave = (h.fichero, h.funcion)
        if clave in CONSULTAS_SIN_FILTRO_PERMITIDAS:
            conteo_real[clave] = conteo_real.get(clave, 0) + 1

    desajustes: list[str] = []
    for clave, exc in CONSULTAS_SIN_FILTRO_PERMITIDAS.items():
        actual = conteo_real.get(clave, 0)
        if actual != exc.consultas:
            desajustes.append(
                f"{clave}: esperaba {exc.consultas} consulta(s) sin filtro, "
                f"encontró {actual}"
            )
    assert desajustes == [], (
        "La lista blanca está desactualizada o una función permitida añadió "
        "otra consulta sin filtro:\n" + "\n".join(desajustes)
    )


# ─────────────────────────────────────────────────────────────────────
# Autopruebas del detector (garantizan que las reglas de arriba sí atrapan)
# ─────────────────────────────────────────────────────────────────────


def test_detector_atrapa_borrados_de_membresias_y_shares():
    fuente_mala = """
from sqlalchemy import delete, text
from app.models.team import TeamMember, TeamShare

def borrar_por_tipo(db, member: TeamMember, share: TeamShare):
    db.delete(member)
    db.delete(share)

def borrar_inferido(session, mid, sid):
    m = session.get(TeamMember, mid)
    session.delete(m)
    s = session.query(TeamShare).filter(TeamShare.id == sid).first()
    session.delete(s)

def borrar_sin_tipo(db, member):
    db.delete(member)

def borrar_en_masa(db, team_id):
    db.query(TeamMember).filter(TeamMember.team_id == team_id).delete()
    db.query(TeamShare).filter(TeamShare.team_id == team_id).delete(
        synchronize_session=False
    )
    q = db.query(TeamMember).filter(TeamMember.team_id == team_id)
    q.delete()

def borrar_core(session, tid):
    session.execute(delete(TeamMember).where(TeamMember.team_id == tid))
    session.execute(delete(TeamShare.__table__))
    session.execute(TeamMember.__table__.delete())

def borrar_sql(conn, tid):
    conn.execute(text("DELETE FROM team.members WHERE team_id = :t"), {"t": tid})
    conn.execute(text("DELETE FROM team.team_shares WHERE team_id = :t"), {"t": tid})
    conn.execute(text(f"DELETE FROM team.team_members WHERE team_id = '{tid}'"))
"""
    deletes, _ = _analizar_fuente("app/ejemplo_malo.py", fuente_mala)
    por_fn: dict[str, int] = {}
    for h in deletes:
        por_fn[h.funcion] = por_fn.get(h.funcion, 0) + 1

    assert por_fn["borrar_por_tipo"] == 2
    assert por_fn["borrar_inferido"] == 2
    assert por_fn["borrar_sin_tipo"] == 1
    assert por_fn["borrar_en_masa"] == 3
    assert por_fn["borrar_core"] == 3
    assert por_fn["borrar_sql"] == 3


def test_detector_no_marca_falsos_positivos_de_delete():
    fuente_buena = '''
"""Documentación: nunca hagas DELETE FROM team.members ni DELETE FROM team.team_shares."""
from app.models.team import TeamMember, TeamShare, TeamVisibilityRule

def borrar_regla(db, rule: TeamVisibilityRule):
    db.delete(rule)

def borrar_en_redis(pipe, keys):
    pipe.delete(*keys)

def permisos_sql(op):
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON team.team_shares TO app_user")
'''
    deletes, _ = _analizar_fuente("app/ejemplo_bueno.py", fuente_buena)
    assert deletes == []


def test_detector_atrapa_consultas_sin_filtro_orm_y_sql():
    fuente_mala = """
from sqlalchemy import or_, select, text
from sqlalchemy.orm import aliased
from app.models.team import TeamMember, TeamShare
from app.services.team_membership_filters import active_member_filter

def query_sin_filtro(db, team_id):
    return db.query(TeamMember).filter(TeamMember.team_id == team_id).all()

def join_sin_filtro(db, team_id):
    return (
        db.query(TeamShare)
        .join(TeamMember, TeamMember.id == TeamShare.member_id)
        .filter(TeamShare.team_id == team_id)
        .all()
    )

def get_por_pk(db, member_id):
    return db.get(TeamMember, member_id)

def core_select_sin_filtro(conn, team_id):
    return conn.execute(select(TeamMember).where(TeamMember.team_id == team_id)).all()

def segundo_alias_sin_filtro(db, team_id):
    viewer = aliased(TeamMember)
    sharer = aliased(TeamMember)
    return (
        db.query(viewer, sharer)
        .filter(viewer.team_id == team_id, active_member_filter(viewer))
        .all()
    )

def filtro_debilitado_con_or(db, team_id):
    return (
        db.query(TeamMember)
        .filter(or_(TeamMember.role == "OWNER", active_member_filter()))
        .all()
    )

def filtro_negado(db, team_id):
    return db.query(TeamMember).filter(~active_member_filter()).all()

def filtro_condicional_en_rama(db, team_id, solo_activos):
    q = db.query(TeamMember).filter(TeamMember.team_id == team_id)
    if solo_activos:
        q = q.filter(active_member_filter())
    return q.all()

def externa_sin_filtro_con_subconsulta_filtrada(db, team_id):
    from sqlalchemy import exists
    return (
        db.query(TeamMember)
        .filter(exists(select(1).where(TeamMember.team_id == team_id, active_member_filter())))
        .all()
    )

def sql_crudo_sin_constante(conn, team_id, flag):
    from app.services.team_membership_filters import ACTIVE_MEMBER_SQL
    conn.execute(text("SELECT id FROM team.members WHERE team_id = :t"), {"t": team_id})
    conn.execute(
        text("SELECT id FROM team.members WHERE team_id = :t AND ended_at IS NULL"),
        {"t": team_id},
    )
    sql = "SELECT id FROM team.members tm WHERE tm.team_id = :t"
    conn.execute(text(sql), {"t": team_id})
    cond = ACTIVE_MEMBER_SQL("tm") if flag else "TRUE"
    conn.execute(text(f"SELECT id FROM team.members tm WHERE {cond}"))
"""
    _, consultas = _analizar_fuente("app/ejemplo_malo.py", fuente_mala)
    por_fn: dict[str, int] = {}
    for h in consultas:
        por_fn[h.funcion] = por_fn.get(h.funcion, 0) + 1

    assert por_fn == {
        "query_sin_filtro": 1,
        "join_sin_filtro": 1,
        "get_por_pk": 1,
        "core_select_sin_filtro": 1,
        "segundo_alias_sin_filtro": 1,
        "filtro_debilitado_con_or": 1,
        "filtro_negado": 1,
        "filtro_condicional_en_rama": 1,
        "externa_sin_filtro_con_subconsulta_filtrada": 1,
        "sql_crudo_sin_constante": 4,
    }


def test_detector_reconoce_filtros_orm_y_fragmentos_sql_en_text():
    fuente_buena = """
from sqlalchemy import select, text
from sqlalchemy.orm import aliased
from app.models.team import TeamMember, TeamShare
from app.services.team_membership_filters import (
    ACTIVE_MEMBER_SQL,
    NOT_ENDED_SQL,
    active_member_filter,
    member_now_param,
    not_ended_filter,
)

def con_active_y_not_ended(db, team_id, member_id):
    a = db.query(TeamMember).filter(TeamMember.team_id == team_id, active_member_filter()).all()
    b = db.query(TeamMember).filter(TeamMember.id == member_id, not_ended_filter()).first()
    return a, b

def con_dos_aliases(db, moment):
    viewer = aliased(TeamMember)
    sharer = aliased(TeamMember)
    return (
        db.query(TeamShare)
        .join(sharer, sharer.id == TeamShare.member_id)
        .join(viewer, viewer.team_id == TeamShare.team_id)
        .filter(active_member_filter(viewer, moment), active_member_filter(sharer, moment))
        .all()
    )

def con_variable_filtro(conn, team_id, solo_vigentes):
    miembros = TeamMember.__table__
    filtro = (
        active_member_filter(miembros)
        if solo_vigentes
        else not_ended_filter(miembros)
    )
    return conn.execute(
        select(miembros.c.user_id).where(miembros.c.team_id == team_id, filtro)
    ).all()

def con_text_y_constantes_sql(conn, team_id):
    conn.execute(
        text(
            f"SELECT id FROM team.members tm "
            f"WHERE tm.team_id = :t AND {ACTIVE_MEMBER_SQL('tm')}"
        ),
        {"t": team_id, **member_now_param()},
    )
    conn.execute(
        text(
            "SELECT id FROM team.members tm WHERE tm.team_id = :t AND "
            + NOT_ENDED_SQL("tm")
        ),
        {"t": team_id},
    )
    sql = f"SELECT id FROM team.members tm WHERE {ACTIVE_MEMBER_SQL('tm')}"
    conn.execute(text(sql), member_now_param())

def ddl_no_es_consulta(op):
    op.execute("ALTER TABLE team.members ADD COLUMN IF NOT EXISTS nota text")
"""
    deletes, consultas = _analizar_fuente("app/ejemplo_bueno.py", fuente_buena)
    assert deletes == []
    assert consultas == []
