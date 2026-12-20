import hashlib
import logging
import random
from datetime import timedelta
from typing import Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.api.deps import (
    BearerAuth,
    get_cuenta_de_marca,
    get_current_user_full,
    get_current_user_full_aunque_suspendida,
    get_current_user_identity,
    get_data_token_issuer,
    get_identity_provider,
    get_identity_provider_para_login,
    get_request_locale,
    get_scope_store,
)
from app.core.i18n import t
from app.core.security import verificar_access_token_para_refresco
from app.db.session import get_db
from app.models.account import Account, AccountStatus
from app.models.account_user import AccountRole, AccountUser
from app.models.organization import Organization, OrganizationStatus
from app.models.organization_user import (
    MembershipStatus,
    OrganizationRole,
    OrganizationUser,
)
from app.models.permission import PermissionScope
from app.models.token_confirmacion import TokenConfirmacion, TokenType
from app.models.user import User, UserStatus
from app.observability.metrics import record_auth_attempt, record_session_delta
from app.schemas.account import (
    AccountOut,
    AuthMeResponse,
    OnboardingRequest,
    OnboardingResponse,
)
from app.schemas.suspension import bloqueo_a_salida
from app.schemas.tenant_config import MarcaDeSesionOut
from app.schemas.user import (
    ChangePasswordRequest,
    ChangePasswordResponse,
    ConfirmEmailResponse,
    DataTokenResponse,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    LogoutResponse,
    RefreshTokenRequest,
    RefreshTokenResponse,
    ResendVerificationRequest,
    ResendVerificationResponse,
    ResetPasswordRequest,
    ResetPasswordResponse,
    UserLogin,
    UserLoginResponse,
    UserOrganizationOut,
)
from app.services import account_capabilities, permisos, suspension
from app.services.data_token_issuance import revoke_sessions_for_user
from app.services.identity import (
    AutenticacionIncompleta,
    CredencialesInvalidas,
    CredencialNoEncontrada,
    CredencialSinConfirmar,
    ErrorDeIdentidad,
    HandleYaExiste,
    IdentityProvider,
    ParametroInvalido,
    PasswordRechazada,
    ProveedorSaturado,
    proveedor_para_cuenta,
)
from app.services.notifications import (
    send_password_reset_email,
    send_verification_email,
)
from app.services.tenancy import marca_de_sesion
from app.utils.datetime import utcnow
from app.utils.security import generate_temporary_password, generate_verification_token

logger = logging.getLogger(__name__)

router = APIRouter()

# Security bearer para obtener el token.
# Se reutiliza BearerAuth (401 en vez del 403 por defecto) para que el contrato de
# autenticación sea el mismo en todo el servicio.
security = BearerAuth()

# Este módulo ya no conoce a Cognito: habla con un `IdentityProvider`, que
# recibe por dependencia. El cliente de boto3, el SECRET_HASH y la traducción
# de `ClientError` viven en `app/services/identity/cognito.py`.
#
# El handle con el que se autentica es `user.external_id`, no el correo. Hoy
# valen lo mismo para toda fila existente —la 028 lo rellenó desde el correo y
# su trigger lo mantiene—, y a partir de la rebanada B2 dejarán de valerlo.


def _revocar_todas_las_sesiones(idp: IdentityProvider, store, user: User) -> None:
    """Corta las sesiones vivas de un usuario, en los dos planos.

    POR QUE EXISTE
    ==============
    Hasta la v1.30.1 esto sólo pasaba en `/auth/logout`. Cambiar o restablecer
    la contraseña no cerraba nada, y el refresh token de este pool **vale 90
    días**: quien sospechaba que le habían robado la credencial cambiaba su
    contraseña y el intruso seguía renovando sesión durante meses. El único
    gesto que la cortaba era un logout, que es justo lo que no hace quien no
    sabe que lo hackearon.

    QUE CORTA, Y CUANDO
    ===================
    - **El plano de datos, al instante**: borrar el alcance en Valkey invalida
      los data tokens ya emitidos, que es lo que da acceso al mapa.
    - **El plano de control, en cuanto caduque el access token**: revocar en el
      proveedor mata los refresh tokens —nadie puede renovar— pero los access
      tokens ya emitidos siguen siendo válidos hasta su vencimiento, que en este
      pool se mide en minutos. No se promete más que eso.

    Se revoca **primero el plano de datos**: si el proveedor fallara, la sesión
    del mapa ya está cortada. Al revés, un fallo aquí dejaría un data token vivo
    tras una revocación aparentemente correcta — el mismo orden que usa el
    logout, y por la misma razón.
    """
    revoke_sessions_for_user(store, user.id)
    idp.revocar_sesiones_de(handle=user.external_id)


def _huella(valor: str) -> str:
    """Los primeros 12 hex del SHA-256: identifica sin revelar.

    Para los logs de `/auth/refresh`, que no traían nada con qué atribuir una
    renovación. Con la del usuario se sabe de quién es; con la del refresh
    token, si dos renovaciones son una carrera (el mismo token dos veces) o dos
    sesiones que coinciden en el tiempo. 48 bits de un token de alta entropía no
    sirven para reconstruirlo ni para probar candidatos.
    """
    return hashlib.sha256(valor.encode()).hexdigest()[:12]


def _proveedor_para_usuario(db: Session, brand_account_id) -> IdentityProvider:
    """El proveedor de identidad de la marca de un usuario ya identificado.

    Hermano de `get_identity_provider_para_login` (`app/api/deps.py`), que
    resuelve la marca por `Host` porque ahí todavía no hay usuario. Aquí ya lo
    hay —viene de una fila, un token o una sesión— así que se resuelve por su
    propio `brand_account_id`, sin que importe qué dominio hizo la petición.

    Se usa como **sobreescritura guardada**: los endpoints que la llaman
    siguen declarando `idp: IdentityProvider = Depends(get_identity_provider)`
    y sólo invocan esto cuando `brand_account_id` no es `None`. Mientras no
    exista ningún `tenant_domains` verificado en producción eso nunca pasa, así
    que el `idp` inyectado por pruebas (`dependency_overrides`) sigue
    gobernando exactamente como antes — igual que el resto de B3, inerte por
    diseño hasta que exista una marca real.
    """
    marca = db.get(Account, brand_account_id) if brand_account_id else None
    return proveedor_para_cuenta(marca)


# ------------------------------------------
# Registro de usuario (Onboarding)
# ------------------------------------------
@router.post(
    "/register", response_model=OnboardingResponse, status_code=status.HTTP_201_CREATED
)
def register_user(
    data: OnboardingRequest,
    db: Session = Depends(get_db),
    idp: IdentityProvider = Depends(get_identity_provider_para_login),
    marca: Optional[Account] = Depends(get_cuenta_de_marca),
    locale: str = Depends(get_request_locale),
):
    """
    Registro rápido - Crea Account + Organization + User.

    Este endpoint representa el alta inicial de una cuenta, NO el perfil completo.
    Soporta onboarding progresivo para personas, familias y empresas.

    FLUJO:
    ======
    1. Validar que el email NO exista en users, dentro de la marca resuelta
    2. Crear Account (raíz comercial)
    3. Crear Organization default (raíz operativa)
    4. Crear User master, con el `brand_account_id` de la marca resuelta
    5. Crear membership OWNER en organization_users
    6. Crear membership OWNER en account_users
    7. Registrar usuario en Cognito (o el proveedor que corresponda a la marca)
    8. Enviar email de verificación

    `marca` (rebanada B3) es la `Account` de marca resuelta por `Host` — no la
    `Account` que este endpoint crea, que es la del cliente nuevo. `None`
    significa la marca por defecto, donde está todo el mundo hoy: no existe
    todavía ningún `tenant_domains` verificado en producción, así que el
    comportamiento no cambia para nadie con este release. Ver §26 del
    documento de arquitectura.

    Returns:
        OnboardingResponse con account_id, organization_id, user_id
    """
    marca_id = marca.id if marca else None

    # 1️⃣ ÚNICA VALIDACIÓN: Email debe ser único dentro de la marca
    existing_user = (
        db.query(User)
        .filter(User.email == data.email, User.brand_account_id == marca_id)
        .first()
    )
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("auth.user_already_exists", locale),
        )

    # 2️⃣ Crear Account (raíz comercial)
    account = Account(
        name=data.account_name,
        billing_email=data.billing_email or data.email,
        country=data.country,
        timezone=data.timezone or "UTC",
        status=AccountStatus.ACTIVE,
    )
    db.add(account)
    db.flush()

    # 3️⃣ Crear Organization default
    org_name = (
        data.organization_name if data.organization_name else f"ORG {data.account_name}"
    )

    organization = Organization(
        account_id=account.id,
        name=org_name,
        billing_email=data.billing_email or data.email,
        country=data.country,
        timezone=data.timezone or "UTC",
        status=OrganizationStatus.ACTIVE,
    )
    db.add(organization)
    db.flush()

    # 4️⃣ Crear User master
    user_full_name = data.name if data.name else data.account_name

    # Handle UUID, no el correo — mismo motivo que ya aplicó B2 a
    # `accept_invitation` (`users.py:239`): `external_id` es único por
    # proveedor pero NO por marca (`uq_users_proveedor_external_id`), así que
    # si dos altas en marcas distintas heredaran el default "handle = correo"
    # chocarían entre sí aunque sus `brand_account_id` sean distintos. Sin
    # esto, el registro bajo una segunda marca con un correo ya usado en la
    # marca por defecto fallaría con un 500 en vez de crear la credencial.
    handle = str(uuid4())

    user = User(
        default_organization_id=organization.id,
        email=data.email,
        full_name=user_full_name,
        is_master=True,
        email_verified=False,
        brand_account_id=marca_id,
        external_id=handle,
    )
    db.add(user)
    db.flush()

    # 5️⃣ Crear membership OWNER en organization_users
    membership = OrganizationUser(
        organization_id=organization.id,
        user_id=user.id,
        role=OrganizationRole.OWNER,
    )
    db.add(membership)
    db.flush()

    # 6️⃣ Crear membership OWNER en account_users
    account_membership = AccountUser(
        account_id=account.id,
        user_id=user.id,
        role=AccountRole.OWNER.value,
    )
    db.add(account_membership)
    db.flush()

    # 8️⃣ Registrar la credencial en el proveedor de identidad
    try:
        cognito_sub = idp.crear_credencial(
            handle=handle,
            email=data.email,
            full_name=user_full_name,
        )
        idp.fijar_password(handle=handle, password=data.password)

        if cognito_sub:
            user.cognito_sub = cognito_sub

        logger.info(
            "auth.register.credential_created",
            extra={"user_id": str(user.id), "method": "cognito"},
        )

    except ErrorDeIdentidad as e:
        logger.error(
            "auth.register.identity_failed",
            extra={"user_id": str(user.id), "error_code": e.codigo},
        )
        db.rollback()

        if isinstance(e, HandleYaExiste):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=t("auth.handle_already_exists", locale, email=data.email),
            )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=t("auth.register_failed", locale),
        )

    # 9️⃣ Generar token y enviar email de verificación
    verification_token_str = generate_verification_token()
    token = TokenConfirmacion(
        token=verification_token_str,
        user_id=user.id,
        type=TokenType.EMAIL_VERIFICATION,
        password_temp=data.password,
    )
    db.add(token)

    db.commit()
    db.refresh(account)
    db.refresh(organization)
    db.refresh(user)

    # Enviar email de verificación (NO falla el endpoint si falla)
    try:
        email_sent = send_verification_email(
            data.email, verification_token_str, db, marca_id, locale=locale
        )
        if email_sent:
            logger.info(
                "auth.register.verification_email_sent",
                extra={"user_id": str(user.id)},
            )
        else:
            logger.warning(
                "auth.register.verification_email_failed",
                extra={"user_id": str(user.id)},
            )
    except Exception as e:
        logger.warning(
            "auth.register.verification_email_error",
            extra={"user_id": str(user.id), "error_type": type(e).__name__},
        )

    return OnboardingResponse(
        account_id=account.id,
        organization_id=organization.id,
        user_id=user.id,
    )


# ------------------------------------------
# Obtener mi cuenta (Account)
# ------------------------------------------
def _get_account_for_user(db: Session, user: User, locale: str = "es") -> Account:
    """
    Obtiene el Account asociado al usuario a través de su organización.
    """
    organization = (
        db.query(Organization).filter(Organization.id == user.organization_id).first()
    )
    if not organization:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=t("auth.organization_not_found", locale),
        )

    account = db.query(Account).filter(Account.id == organization.account_id).first()
    if not account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=t("auth.account_not_found", locale),
        )

    return account


@router.get("/me", response_model=AuthMeResponse)
def get_my_account(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_full_aunque_suspendida),
    locale: str = Depends(get_request_locale),
):
    """
    Obtiene el Account del usuario autenticado junto con su rol.

    Resuelve el Account a través de la organización del usuario.
    Incluye el rol del usuario en su organización actual.

    Contesta aunque la organización esté suspendida o borrada —es por donde
    el cliente se entera—, con el motivo en `access_blocked`.
    """
    account = _get_account_for_user(db, current_user, locale=locale)

    # Obtener el rol del usuario en su organización
    membership = (
        db.query(OrganizationUser)
        .filter(
            OrganizationUser.user_id == current_user.id,
            OrganizationUser.organization_id == current_user.organization_id,
        )
        .first()
    )

    # El rol puede ser un enum o un string dependiendo de cómo se guardó
    if membership:
        role = (
            membership.role.value
            if hasattr(membership.role, "value")
            else membership.role
        )
    else:
        role = "member"

    # El rol de cuenta es otra membresía (account_users), no el de la
    # organización: quien entró por invitación a una organización no lo tiene.
    membresia_de_cuenta = (
        db.query(AccountUser)
        .filter(
            AccountUser.account_id == account.id,
            AccountUser.user_id == current_user.id,
        )
        .first()
    )
    account_role = membresia_de_cuenta.role if membresia_de_cuenta else None

    return AuthMeResponse(
        account=AccountOut.model_validate(account),
        role=role,
        organization_id=current_user.organization_id,
        account_role=account_role,
        account_permissions=sorted(
            permisos.permisos_de_rol(db, PermissionScope.ACCOUNT.value, account_role)
        ),
        account_capabilities=_capabilities_de_cuenta(db, account.id),
        brand=MarcaDeSesionOut(**marca_de_sesion(current_user.brand_account_id, db)),
        access_blocked=bloqueo_a_salida(
            suspension.bloqueo_de(db, current_user.organization_id), role
        ),
    )


def _capabilities_de_cuenta(db: Session, account_id) -> dict:
    """
    Las capabilities comerciales resueltas, para la sesión.

    Un `account_path` roto hace que el resolvedor se niegue a responder
    (`CaminoDeCuentaInvalido`, §17). Aquí eso no tumba `/auth/me` —la sesión
    entera de todos los clientes depende de este endpoint—: se registra y se
    devuelve vacío, que el cliente lee como «nada concedido». Quien autoriza
    sigue siendo cada endpoint, que vuelve a resolver y falla por su cuenta.
    """
    try:
        resueltas = account_capabilities.resolver_todas(db, account_id)
    except account_capabilities.CaminoDeCuentaInvalido:
        logger.error(
            "auth.me.capabilities_sin_camino",
            extra={"account_id": str(account_id)},
        )
        return {}
    return {code: cap.value for code, cap in resueltas.items()}


# ------------------------------------------
# Organizaciones del usuario — selector de cuenta (B3, §26)
# ------------------------------------------
@router.get("/organizations", response_model=list[UserOrganizationOut])
def list_my_organizations(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_identity),
):
    """
    Las organizaciones donde el usuario autenticado tiene membresía activa.

    Es el punto de entrada del selector de cuenta: el cliente llama aquí tras
    el login y, si la lista trae más de una fila, muestra el selector; con una
    sola (el caso de todo el mundo hoy) no hay nada que elegir. Cambiar de
    organización activa es mandar su `organization_id` en la cabecera
    `X-Organization-Id` en las peticiones siguientes — `_load_current_user`
    (`app/api/deps.py`) la valida contra esta misma membresía en cada una.

    Autentica sólo la identidad (`get_current_user_identity`): no valida la
    organización por defecto ni lee la cabecera. Es la salida cuando la
    organización en la que se actúa deja de ser válida, así que no puede
    depender de ella. `OrganizationService.reparar_organizacion_por_defecto`
    impide que la por defecto quede rota; esto es la red por si algún camino
    futuro se la salta.
    """
    filas = (
        db.query(OrganizationUser, Organization)
        .join(Organization, Organization.id == OrganizationUser.organization_id)
        .filter(
            OrganizationUser.user_id == current_user.id,
            OrganizationUser.status == MembershipStatus.ACTIVE.value,
        )
        .order_by(Organization.name)
        .all()
    )

    return [
        UserOrganizationOut(
            organization_id=organization.id,
            name=organization.name,
            role=(
                membership.role.value
                if hasattr(membership.role, "value")
                else membership.role
            ),
            # Contra la columna y no contra `current_user.organization_id`:
            # esa propiedad devuelve la organización activa si la petición
            # trajo `X-Organization-Id`, y aquí se pregunta por la de siempre.
            is_default=organization.id == current_user.default_organization_id,
            access_blocked=bloqueo_a_salida(
                suspension.bloqueo_de(db, organization.id),
                getattr(membership.role, "value", membership.role),
            ),
        )
        for membership, organization in filas
    ]


# ------------------------------------------
# Login de usuario
# ------------------------------------------
@router.post("/login", response_model=UserLoginResponse, status_code=status.HTTP_200_OK)
def login_user(
    credentials: UserLogin,
    request: Request,
    db: Session = Depends(get_db),
    issuer=Depends(get_data_token_issuer),
    store=Depends(get_scope_store),
    idp: IdentityProvider = Depends(get_identity_provider_para_login),
    marca: Optional[Account] = Depends(get_cuenta_de_marca),
    locale: str = Depends(get_request_locale),
):
    """
    Autentica un usuario con sus credenciales.

    Proceso:
    1. Verifica que el usuario exista, dentro de la marca resuelta por `Host`
    2. Verifica que el email esté verificado
    3. Autentica con el proveedor de identidad de esa marca
    4. Actualiza el last_login_at
    5. Retorna la información del usuario y los tokens de Cognito

    `marca` (rebanada B3) es `None` cuando ni el `Host` ni la cabecera
    `X-Brand-Host` resuelven a un `tenant_domains` verificado — el caso de todo
    el tráfico hoy. `None` es la marca por defecto, nunca un error: ver §26 del
    documento de arquitectura. La respuesta lleva en `brand` la marca con la que
    quedó la sesión, que es la que el cliente debe guardar.

    Códigos de error:
    - 404: Usuario no encontrado
    - 403: Email no verificado
    - 401: Credenciales inválidas
    """
    marca_id = marca.id if marca else None

    # 1️⃣ Buscar el usuario en la base de datos, dentro de esa marca
    user = (
        db.query(User)
        .filter(User.email == credentials.email, User.brand_account_id == marca_id)
        .first()
    )

    if not user:
        record_auth_attempt("cognito", "failure")
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=t("auth.user_not_found", locale),
        )

    # 2️⃣ Verificar que el email esté verificado
    if not user.email_verified:
        record_auth_attempt("cognito", "failure")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=t("auth.email_not_verified", locale),
        )

    # 3️⃣ Autenticar contra el proveedor de identidad
    try:
        sesion = idp.autenticar(
            handle=user.external_id,
            password=credentials.password,
        )
        access_token = sesion.access_token
        id_token = sesion.id_token
        refresh_token = sesion.refresh_token
        expires_in = sesion.expires_in

    except AutenticacionIncompleta as e:
        # El proveedor pide un paso más antes de dar sesión (típicamente un
        # cambio de contraseña forzado). El nombre del reto es texto suyo.
        record_auth_attempt("cognito", "failure")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=t("auth.challenge_required", locale, challenge=e.reto),
        )
    except ErrorDeIdentidad as e:
        logger.warning(
            "auth.login.identity_failed",
            extra={"user_id": str(user.id), "error_code": e.codigo},
        )

        if isinstance(e, CredencialesInvalidas):
            # Sin mensaje del proveedor es el caso en que no hubo sesión ni
            # reto: se responde igual que siempre, sin el punto de más.
            record_auth_attempt("cognito", "failure")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=(
                    t("auth.invalid_credentials_with_msg", locale, message=e.mensaje)
                    if e.mensaje
                    else t("auth.invalid_credentials", locale)
                ),
            )
        elif isinstance(e, CredencialNoEncontrada):
            record_auth_attempt("cognito", "failure")
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=t("auth.user_not_found_cognito", locale),
            )
        elif isinstance(e, CredencialSinConfirmar):
            record_auth_attempt("cognito", "failure")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=t("auth.user_not_confirmed_cognito", locale),
            )
        elif isinstance(e, ParametroInvalido):
            record_auth_attempt("cognito", "error")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=t("auth.config_error", locale, message=e.mensaje),
            )
        else:
            record_auth_attempt("cognito", "error")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=t("auth.auth_error", locale, code=e.codigo, message=e.mensaje),
            )

    # 4️⃣ Actualizar el last_login_at del usuario
    user.last_login_at = utcnow()
    db.commit()
    db.refresh(user)

    record_auth_attempt("cognito", "success")
    record_session_delta(1)
    logger.info(
        "auth.login.success",
        extra={
            "user_id": str(user.id),
            "method": "cognito",
            # De dónde salió la marca: con el primer partner, es lo que dice si
            # los móviles están declarando bien (§26).
            "brand_source": getattr(request.state, "fuente_de_marca", "default"),
        },
    )

    # 5️⃣ Retornar la información del usuario y los tokens
    return UserLoginResponse(
        user=user,
        access_token=access_token,
        id_token=id_token,
        refresh_token=refresh_token,
        token_type="Bearer",
        expires_in=expires_in,
        data_token=_try_issue_data_token(db, user, issuer, store),
        brand=MarcaDeSesionOut(**marca_de_sesion(marca_id, db)),
    )


def _try_issue_data_token(db, user, issuer, store) -> Optional[DataTokenResponse]:
    """
    Emite el data token para adjuntarlo al login, o `None` si no se puede.

    Deliberadamente best effort: el plano de datos no debe poder impedir iniciar
    sesión. Si Valkey está caído, el usuario entra igual y verá la aplicación sin
    mapa en vez de no poder entrar; y el cliente reintentará por su cuenta contra
    `POST /auth/data-token`, que sí devuelve 503 porque ahí el token es el único
    producto de la llamada.

    Con la organización por defecto suspendida o borrada tampoco se emite: el
    login sí funciona, para que el cliente pueda mostrar la pantalla de
    suspensión, pero sin acceso a los datos.

    Misma regla que `POST /auth/data-token` ante el outbox de revocaciones
    (NEXUS-S3-05f): antes de emitir se vacían las revocaciones pendientes del
    usuario; si le queda alguna sin aplicar en Valkey —o la base no deja
    comprobarlo—, el login sigue pero sin data token, igual que ante
    `ScopeStoreUnavailable`. Las pendientes de otros usuarios no cuentan.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from app.services.access_control import subject_for_user
    from app.services.data_token_issuance import issue_for_subject
    from app.services.revocation_outbox import pendientes_antes_de_emitir
    from app.services.scope_store import (
        RevocationIndexNotConfigured,
        ScopeStoreUnavailable,
    )
    from app.utils.data_token import DataTokenKeyNotConfigured

    if suspension.bloqueo_de(db, user.organization_id) is not None:
        return None

    try:
        pendientes = pendientes_antes_de_emitir(
            user.id, bind=db.get_bind(), store=store
        )
    except SQLAlchemyError as exc:
        logger.warning(
            "auth.login.data_token_skipped",
            extra={"error_type": type(exc).__name__},
        )
        return None
    if pendientes:
        logger.warning(
            "auth.login.data_token_skipped",
            extra={"error_type": "RevocationPending", "pending": pendientes},
        )
        return None

    try:
        issued = issue_for_subject(
            db,
            subject=subject_for_user(user),
            subject_id=user.id,
            issuer=issuer,
            store=store,
        )
    except (
        DataTokenKeyNotConfigured,
        ScopeStoreUnavailable,
        RevocationIndexNotConfigured,
        SQLAlchemyError,
    ) as exc:
        logger.warning(
            "auth.login.data_token_skipped",
            extra={"error_type": type(exc).__name__},
        )
        return None

    return DataTokenResponse(
        token=issued.token,
        expires_at=issued.expires_at,
        expires_in=int((issued.expires_at - issued.issued_at).total_seconds()),
    )


# ------------------------------------------
# Forgot Password - Solicitud de recuperación de contraseña
# ------------------------------------------
@router.post(
    "/forgot-password",
    response_model=ForgotPasswordResponse,
    status_code=status.HTTP_200_OK,
)
def forgot_password(
    request: ForgotPasswordRequest,
    db: Session = Depends(get_db),
    marca: Optional[Account] = Depends(get_cuenta_de_marca),
    locale: str = Depends(get_request_locale),
):
    """
    Solicita la recuperación de contraseña para un usuario.

    Proceso:
    1. Verifica que el usuario exista en la base de datos, dentro de la marca
       resuelta por `Host` — mismo criterio que `/auth/login` y
       `/auth/register` desde B3
    2. Genera un código de 6 dígitos aleatorio
    3. Guarda el código en la tabla tokens_confirmacion con tipo PASSWORD_RESET
    4. Envía un correo electrónico con el código de 6 dígitos
    5. Retorna un mensaje de éxito (siempre, incluso si el email no existe, por seguridad)

    Notas de seguridad:
    - Siempre retorna el mismo mensaje, independientemente de si el usuario existe o no,
      para evitar enumerar usuarios válidos del sistema.
    - Sin el filtro por marca, dos cuentas en marcas distintas que compartan
      correo (B3 ya lo permite) podían recibir el código de recuperación de
      la fila equivocada.
    """
    marca_id = marca.id if marca else None

    # 1️⃣ Buscar el usuario en la base de datos, dentro de esa marca
    user = (
        db.query(User)
        .filter(User.email == request.email, User.brand_account_id == marca_id)
        .first()
    )

    if user:
        # 2️⃣ Generar un código de 6 dígitos aleatorio
        reset_code = str(random.randint(100000, 999999))

        # 3️⃣ Guardar el código en la base de datos
        token_record = TokenConfirmacion(
            token=reset_code,
            type=TokenType.PASSWORD_RESET,
            user_id=user.id,
            email=user.email,
            expires_at=utcnow() + timedelta(hours=1),  # Expira en 1 hora
            used=False,
        )
        db.add(token_record)
        db.commit()

        # 4️⃣ Enviar correo electrónico con el código de 6 dígitos
        email_sent = send_password_reset_email(
            user.email, reset_code, db, marca_id, locale=locale
        )
        if email_sent:
            logger.info(
                "auth.password_reset.email_sent",
                extra={"user_id": str(user.id)},
            )
        else:
            logger.warning(
                "auth.password_reset.email_failed",
                extra={"user_id": str(user.id)},
            )
    else:
        # Por seguridad, no revelar que el usuario no existe
        logger.info("auth.password_reset.unknown_user")

    # 5️⃣ Siempre retornar el mismo mensaje de éxito (por seguridad)
    return ForgotPasswordResponse(
        message=t("auth.forgot_password_sent", locale),
    )


# ------------------------------------------
# Reset Password - Restablecimiento de contraseña con código
# ------------------------------------------
@router.post(
    "/reset-password",
    response_model=ResetPasswordResponse,
    status_code=status.HTTP_200_OK,
)
def reset_password(
    request: ResetPasswordRequest,
    db: Session = Depends(get_db),
    idp: IdentityProvider = Depends(get_identity_provider_para_login),
    store=Depends(get_scope_store),
    marca: Optional[Account] = Depends(get_cuenta_de_marca),
    locale: str = Depends(get_request_locale),
):
    """
    Restablece la contraseña de un usuario utilizando un código de verificación de 6 dígitos.

    Proceso:
    1. Busca el usuario por email, dentro de la marca resuelta por `Host`
    2. Busca y valida el código en la base de datos, para ESE usuario
    3. Verifica que el código no haya expirado
    4. Verifica que el código no haya sido usado
    5. Actualiza la contraseña en el proveedor de identidad de esa marca
    6. Marca el código como usado
    7. Retorna un mensaje de éxito

    Códigos de error:
    - 400: Código inválido, expirado o ya usado
    - 404: Usuario no encontrado
    - 500: Error al actualizar la contraseña en Cognito

    `marca`/`idp` (rebanada posterior a B3): sin el filtro por marca en el
    paso 1, y sin que el paso 2 se amarrara al usuario ya resuelto en vez de
    volver a buscar por correo, dos cuentas en marcas distintas con el mismo
    correo podían desincronizarse — el código de una le cambiaba la
    contraseña a la otra. Ver §26 del documento de arquitectura.
    """
    marca_id = marca.id if marca else None

    # 1️⃣ Buscar el usuario en la base de datos, dentro de esa marca
    user = (
        db.query(User)
        .filter(User.email == request.email, User.brand_account_id == marca_id)
        .first()
    )

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=t("auth.user_not_found", locale),
        )

    # 2️⃣ Buscar el código en la base de datos — amarrado al usuario ya
    # resuelto, no a `request.email` otra vez: son dos lecturas
    # independientes, y sólo una pasó por el filtro de marca.
    token_record = (
        db.query(TokenConfirmacion)
        .filter(
            TokenConfirmacion.token == request.code,
            TokenConfirmacion.type == TokenType.PASSWORD_RESET,
            TokenConfirmacion.user_id == user.id,
        )
        .first()
    )

    if not token_record:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("auth.invalid_verification_code", locale),
        )

    # 3️⃣ Verificar que el código no haya expirado
    if token_record.expires_at < utcnow():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("auth.verification_code_expired", locale),
        )

    # 4️⃣ Verificar que el código no haya sido usado
    if token_record.used:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("auth.verification_code_used", locale),
        )

    # 5️⃣ Actualizar la contraseña en el proveedor de identidad
    try:
        idp.fijar_password(handle=user.external_id, password=request.new_password)

        logger.info(
            "auth.password_reset.updated",
            extra={"user_id": str(user.id)},
        )

    except ErrorDeIdentidad as e:
        logger.warning(
            "auth.password_reset.identity_failed",
            extra={"user_id": str(user.id), "error_code": e.codigo},
        )

        if isinstance(e, CredencialNoEncontrada):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=t("auth.user_not_found_cognito", locale),
            )
        elif isinstance(e, PasswordRechazada):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t("auth.invalid_password", locale, message=e.mensaje),
            )
        elif isinstance(e, ParametroInvalido):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t("auth.invalid_parameter", locale, message=e.mensaje),
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=t(
                    "auth.password_update_error",
                    locale,
                    code=e.codigo,
                    message=e.mensaje,
                ),
            )

    # 6️⃣ Cerrar las sesiones que siguieran vivas
    #
    # Quien restablece su contraseña por este camino suele haber perdido el
    # acceso, y a veces porque alguien más lo tiene. Dejar vivas las sesiones
    # anteriores convierte el restablecimiento en un trámite cosmético.
    try:
        _revocar_todas_las_sesiones(idp, store, user)
    except ErrorDeIdentidad as e:
        logger.error(
            "auth.password_reset.revoke_failed",
            extra={"user_id": str(user.id), "error_code": e.codigo},
        )
        # La contraseña YA está cambiada. Callarse sería mentir sobre lo que se
        # consiguió, así que se dice — y se dice qué hacer.
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=t("auth.password_updated_revoke_failed", locale),
        )

    # 7️⃣ Marcar el código como usado
    token_record.used = True
    db.commit()

    # 8️⃣ Retornar mensaje de éxito
    return ResetPasswordResponse(
        message=t("auth.password_reset_success", locale),
    )


# ------------------------------------------
# Change Password - Cambio de contraseña (usuario autenticado)
# ------------------------------------------
@router.patch(
    "/password", response_model=ChangePasswordResponse, status_code=status.HTTP_200_OK
)
def change_password(
    request: ChangePasswordRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_full_aunque_suspendida),
    idp: IdentityProvider = Depends(get_identity_provider),
    store=Depends(get_scope_store),
    locale: str = Depends(get_request_locale),
):
    """
    Cambia la contraseña de un usuario autenticado.

    El usuario debe proporcionar su contraseña actual y la nueva contraseña.
    Utiliza ChangePassword de AWS Cognito para cambiar la contraseña de forma segura.

    Proceso:
    1. Verifica que el usuario esté autenticado
    2. Verifica que el email esté verificado
    3. Valida la contraseña actual con Cognito
    4. Cambia la contraseña usando AdminSetUserPassword
    5. Retorna mensaje de éxito

    Códigos de error:
    - 400: Contraseña actual incorrecta o nueva contraseña inválida
    - 401: Token de acceso inválido o expirado
    - 403: Email no verificado
    - 500: Error al cambiar la contraseña en Cognito

    Nota: Este endpoint requiere autenticación (Bearer token en el header Authorization)

    `idp` se sobreescribe con el proveedor de la marca de `current_user` —ya
    autenticado, así que su `brand_account_id` no depende de ningún `Host`—
    en vez del proveedor por defecto inyectado aquí.
    """

    # 0️⃣ Verificar que el email esté verificado
    if not current_user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=t("auth.email_not_verified_change_password", locale),
        )

    if current_user.brand_account_id:
        idp = _proveedor_para_usuario(db, current_user.brand_account_id)

    # Para usar ChangePassword necesitamos el AccessToken del usuario
    # El access token debe venir en el header Authorization
    # Aquí tenemos un problema: get_current_user_full valida el token pero no lo retorna
    # Necesitamos obtener el access token del header

    # Por seguridad, vamos a usar AdminSetUserPassword en lugar de ChangePassword
    # Esto nos permite cambiar la contraseña sin necesitar el access token
    # Pero primero validamos la contraseña actual autenticando al usuario

    # 1️⃣ Verificar la contraseña actual autenticando contra el proveedor
    try:
        idp.autenticar(
            handle=current_user.external_id,
            password=request.old_password,
        )

        # Si llegamos aquí, la contraseña actual es correcta

    except AutenticacionIncompleta:
        # Un reto solo aparece **después** de que la contraseña verifique, que
        # es lo único que se está comprobando aquí. Se sigue adelante, igual
        # que antes del refactor: el código viejo ni miraba la respuesta.
        pass
    except ErrorDeIdentidad as e:
        if isinstance(e, CredencialesInvalidas):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t("auth.current_password_incorrect", locale),
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=t("auth.verify_current_password_error", locale, code=e.codigo),
            )

    # 2️⃣ Cambiar la contraseña
    try:
        idp.fijar_password(
            handle=current_user.external_id,
            password=request.new_password,
        )

        logger.info(
            "auth.change_password.updated",
            extra={"user_id": str(current_user.id)},
        )

    except ErrorDeIdentidad as e:
        logger.warning(
            "auth.change_password.identity_failed",
            extra={"user_id": str(current_user.id), "error_code": e.codigo},
        )

        if isinstance(e, PasswordRechazada):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t("auth.new_password_requirements", locale, message=e.mensaje),
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=t("auth.update_password_code_error", locale, code=e.codigo),
            )

    # 3️⃣ Cerrar todas las sesiones, incluida la de quien pide el cambio
    try:
        _revocar_todas_las_sesiones(idp, store, current_user)
    except ErrorDeIdentidad as e:
        logger.error(
            "auth.change_password.revoke_failed",
            extra={"user_id": str(current_user.id), "error_code": e.codigo},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=t("auth.password_updated_revoke_failed", locale),
        )

    # 4️⃣ Y devolverle una sesión nueva a quien acaba de hacer lo correcto
    #
    # Sin esto, cambiar la contraseña te echa a ti también: la revocación no
    # distingue tu dispositivo del de nadie. Como la contraseña nueva está aquí
    # mismo, se autentica otra vez —**después** de revocar, o la sesión nueva
    # caería con las demás— y se devuelve.
    #
    # Es **best effort a propósito**: si esto falla, la contraseña ya cambió y
    # las sesiones ya se cortaron, que es lo que importaba. Se responde igual,
    # sin credenciales, y el cliente manda a iniciar sesión.
    sesion = None
    try:
        sesion = idp.autenticar(
            handle=current_user.external_id,
            password=request.new_password,
        )
    except ErrorDeIdentidad as e:
        logger.warning(
            "auth.change_password.session_not_renewed",
            extra={"user_id": str(current_user.id), "error_code": e.codigo},
        )

    # 5️⃣ Retornar mensaje de éxito
    return ChangePasswordResponse(
        message=t("auth.password_changed_success", locale),
        access_token=sesion.access_token if sesion else None,
        id_token=sesion.id_token if sesion else None,
        refresh_token=sesion.refresh_token if sesion else None,
        expires_in=sesion.expires_in if sesion else None,
    )


# ------------------------------------------
# Resend Verification - Reenviar verificación de email
# ------------------------------------------
@router.post(
    "/resend-verification",
    response_model=ResendVerificationResponse,
    status_code=status.HTTP_200_OK,
)
def resend_verification(
    request: ResendVerificationRequest,
    db: Session = Depends(get_db),
    marca: Optional[Account] = Depends(get_cuenta_de_marca),
    locale: str = Depends(get_request_locale),
):
    """
    Reenvía el correo de verificación de email a un usuario no verificado.

    Proceso:
    1. Busca el usuario por email, dentro de la marca resuelta por `Host`
    2. Si no existe o ya está verificado, retorna mensaje genérico (seguridad)
    3. Si existe y no está verificado:
       a. Invalida todos los tokens de verificación anteriores no usados
       b. Genera un nuevo token UUID
       c. Si es usuario master: genera password_temp para Cognito
       d. Si no es master: genera token sin password_temp
       e. Guarda el token en tokens_confirmacion con tipo EMAIL_VERIFICATION
       f. Envía el correo de verificación
    4. Retorna mensaje genérico

    Notas de seguridad:
    - Siempre retorna el mismo mensaje, sin revelar si el usuario existe o ya está verificado
    - Invalida tokens anteriores para evitar que se usen tokens antiguos
    - Sin el filtro por marca, dos cuentas en marcas distintas con el mismo
      correo podían reenviarse mutuamente el token de verificación.
    """
    marca_id = marca.id if marca else None

    # 1️⃣ Buscar el usuario en la base de datos, dentro de esa marca
    user = (
        db.query(User)
        .filter(User.email == request.email, User.brand_account_id == marca_id)
        .first()
    )

    # 2️⃣ Si no existe o ya está verificado, retornar mensaje genérico
    if not user:
        logger.info("auth.resend_verification.unknown_user")
        return ResendVerificationResponse(
            message=t("auth.resend_verification_sent", locale),
        )

    if user.email_verified:
        logger.info(
            "auth.resend_verification.already_verified",
            extra={"user_id": str(user.id)},
        )
        return ResendVerificationResponse(
            message=t("auth.resend_verification_sent", locale),
        )

    # 3️⃣ Usuario existe y no está verificado, continuar con el reenvío

    # a) Buscar tokens anteriores de verificación del usuario (para reutilizar password_temp si es master)
    previous_tokens = (
        db.query(TokenConfirmacion)
        .filter(
            TokenConfirmacion.user_id == user.id,
            TokenConfirmacion.type == TokenType.EMAIL_VERIFICATION,
        )
        .order_by(TokenConfirmacion.created_at.desc())
        .all()
    )

    # b) Si es usuario master, intentar reutilizar password_temp del token más reciente
    password_temp = None
    if user.is_master:
        # Buscar el password_temp del token más reciente (usado o no usado)
        for prev_token in previous_tokens:
            if prev_token.password_temp:
                password_temp = prev_token.password_temp
                logger.info(
                    "auth.resend_verification.reused_temp_password",
                    extra={"user_id": str(user.id)},
                )
                break

        # Si no se encontró password_temp previo, generar uno nuevo (caso excepcional)
        if not password_temp:
            password_temp = generate_temporary_password()
            logger.info(
                "auth.resend_verification.new_temp_password",
                extra={"user_id": str(user.id)},
            )
    else:
        logger.info(
            "auth.resend_verification.no_temp_password",
            extra={"user_id": str(user.id)},
        )

    # c) Invalidar tokens anteriores no usados del usuario
    for token in previous_tokens:
        if not token.used:
            token.used = True

    # d) Generar nuevo token UUID
    verification_token = generate_verification_token()

    # e) Guardar el token en la base de datos
    token_record = TokenConfirmacion(
        token=verification_token,
        type=TokenType.EMAIL_VERIFICATION,
        user_id=user.id,
        email=user.email,
        password_temp=password_temp,  # Reutilizado para masters, None para usuarios normales
        expires_at=utcnow() + timedelta(hours=24),  # Expira en 24 horas
        used=False,
    )
    db.add(token_record)
    db.commit()

    # f) Enviar correo electrónico con el token
    email_sent = send_verification_email(
        user.email, verification_token, db, marca_id, locale=locale
    )
    if email_sent:
        logger.info(
            "auth.resend_verification.email_sent",
            extra={"user_id": str(user.id)},
        )
    else:
        logger.warning(
            "auth.resend_verification.email_failed",
            extra={"user_id": str(user.id)},
        )

    # 4️⃣ Retornar mensaje genérico
    return ResendVerificationResponse(
        message=t("auth.resend_verification_sent", locale),
    )


# ------------------------------------------
# Verify Email - Verificar email con token (unificado)
# ------------------------------------------
@router.post(
    "/verify-email",
    response_model=ConfirmEmailResponse,
    status_code=status.HTTP_200_OK,
)
def verify_email(
    token: str,
    db: Session = Depends(get_db),
    idp: IdentityProvider = Depends(get_identity_provider),
    locale: str = Depends(get_request_locale),
):
    """
    Verifica el email de un usuario utilizando un token de verificación.

    Este endpoint unificado maneja tres flujos diferentes:

    FLUJO A - Usuario master con password_temp:
        - Crea el usuario en Cognito (si no existe)
        - Establece la contraseña usando password_temp
        - Marca email_verified=True en Cognito
        - Actualiza user.cognito_sub en la base local
        - Activa el cliente (client.status = ACTIVE)
        - Marca el token como usado

    FLUJO B - Usuario master sin password_temp:
        - Error controlado indicando que el token es inválido
        - Solicita reenvío de verificación

    FLUJO C - Usuario normal (no master):
        - Marca el email como verificado en base de datos
        - NO crea usuario en Cognito (ya debe existir)
        - NO asigna contraseña
        - NO toca el cliente
        - Marca el token como usado

    Parámetros:
    - token: Token de verificación (query parameter)

    Códigos de error:
    - 400: Token inválido, expirado o ya usado
    - 404: Usuario o cliente no encontrado
    - 500: Error al configurar usuario en Cognito

    `idp` se sobreescribe tras el paso 4️⃣ con el proveedor de la marca del
    usuario (`_proveedor_para_usuario`) en vez de quedarse con el proveedor
    por defecto inyectado aquí: para un master de una marca con Cognito
    propio, el Flujo A tiene que crear la credencial en SU pool, no en el del
    despliegue.
    """
    # 1️⃣ Buscar el token en la base de datos
    token_record = (
        db.query(TokenConfirmacion)
        .filter(
            TokenConfirmacion.token == token,
            TokenConfirmacion.type == TokenType.EMAIL_VERIFICATION,
        )
        .first()
    )

    if not token_record:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("auth.invalid_verification_token", locale),
        )

    # 2️⃣ Verificar que el token no haya expirado
    if token_record.expires_at < utcnow():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("auth.verification_token_expired", locale),
        )

    # 3️⃣ Verificar que el token no haya sido usado
    if token_record.used:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("auth.verification_token_used", locale),
        )

    # 4️⃣ Buscar el usuario asociado al token
    user = db.query(User).filter(User.id == token_record.user_id).first()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=t("auth.user_not_found", locale),
        )

    if user.brand_account_id:
        idp = _proveedor_para_usuario(db, user.brand_account_id)

    # 5️⃣ Si el usuario ya está verificado, retornar error amigable
    if user.email_verified:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("auth.email_already_verified", locale),
        )

    # ========================================
    # FLUJO C - Usuario normal (NO master)
    # ========================================
    if not user.is_master:
        # Simplemente marcar email verificado
        user.email_verified = True
        token_record.used = True
        db.commit()

        logger.info(
            "auth.verify_email.member_verified",
            extra={"user_id": str(user.id)},
        )

        return ConfirmEmailResponse(
            message=t("auth.email_verified_member_success", locale),
        )

    # ========================================
    # Usuario ES master - validar password_temp
    # ========================================

    # FLUJO B - Usuario master sin password_temp
    if not token_record.password_temp:
        logger.warning(
            "auth.verify_email.master_missing_temp_password",
            extra={"user_id": str(user.id)},
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=t("auth.master_missing_temp_password", locale),
        )

    # ========================================
    # FLUJO A - Usuario master con password_temp
    # ========================================

    # Buscar la organización asociada
    organization = (
        db.query(Organization).filter(Organization.id == user.organization_id).first()
    )

    if not organization:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=t("auth.organization_not_found", locale),
        )

    # ¿Existe ya la credencial en el proveedor?
    try:
        cognito_sub = idp.sujeto_de(handle=user.external_id)
    except ErrorDeIdentidad as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=t("auth.cognito_verify_user_error", locale, message=e.mensaje),
        )

    user_exists = cognito_sub is not None
    logger.info(
        "auth.verify_email.master_lookup",
        extra={"user_id": str(user.id), "credential_exists": user_exists},
    )

    try:
        if not user_exists:
            cognito_sub = idp.crear_credencial(
                handle=user.external_id,
                email=user.email,
                full_name=user.full_name or "",
                email_verificado=True,
            )

            logger.info(
                "auth.verify_email.master_created",
                extra={"user_id": str(user.id)},
            )

        # Establecer contraseña permanente del usuario (ya sea nuevo o existente)
        idp.fijar_password(
            handle=user.external_id,
            password=token_record.password_temp,
        )

        # Asegurarse de que el email esté verificado en el proveedor
        if user_exists:
            idp.marcar_correo_verificado(handle=user.external_id, email=user.email)

        if not cognito_sub:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=t("auth.cognito_sub_missing", locale),
            )

        logger.info(
            "auth.verify_email.master_password_set",
            extra={"user_id": str(user.id)},
        )

    except ErrorDeIdentidad as e:
        logger.warning(
            "auth.verify_email.identity_failed",
            extra={"user_id": str(user.id), "error_code": e.codigo},
        )

        if isinstance(e, PasswordRechazada):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t("auth.invalid_password", locale, message=e.mensaje),
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=t(
                    "auth.cognito_configure_user_error",
                    locale,
                    code=e.codigo,
                    message=e.mensaje,
                ),
            )

    # Actualizar usuario en la base de datos
    user.cognito_sub = cognito_sub
    user.email_verified = True

    # Actualizar organización a ACTIVE
    organization.status = OrganizationStatus.ACTIVE

    # Marcar token como usado y limpiar contraseña temporal
    token_record.used = True
    token_record.password_temp = None  # Limpiar contraseña por seguridad

    db.commit()

    logger.info(
        "auth.verify_email.organization_activated",
        extra={"user_id": str(user.id), "organization_id": str(organization.id)},
    )

    return ConfirmEmailResponse(
        message=t("auth.email_verified_master_success", locale),
    )


# ------------------------------------------
# Refresh Token - Renovar access token usando refresh token
# ------------------------------------------
def _token_de_la_cabecera(authorization: Optional[str]) -> Optional[str]:
    """Extrae el token de un `Authorization: Bearer <token>`, o None."""
    if not authorization:
        return None
    partes = authorization.split(None, 1)
    if len(partes) != 2 or partes[0].lower() != "bearer":
        return None
    token = partes[1].strip()
    return token or None


def _usuario_para_renovar(
    *,
    authorization: Optional[str],
    db: Session,
    locale: str = "es",
) -> User:
    """Resuelve la fila con la que se firma el SECRET_HASH de la renovación.

    **Un solo camino: la cabecera.** Es el contrato D2 de §24. Se valida el
    access token admitiendo que esté vencido —si no lo estuviera, el cliente no
    estaría renovando—, se saca el `sub` y se resuelve la fila. El handle es su
    `external_id`, que es opaco: correo para los usuarios de antes, UUID para los
    que cree B2. No le pide nada nuevo al cliente, que manda el token que ya
    tiene guardado.

    Devuelve la fila completa, no sólo el handle: `refresh_token` también
    necesita su `brand_account_id` para elegir el proveedor de identidad
    correcto (`_proveedor_para_usuario`).

    Aquí había un segundo camino, por el campo `email` del cuerpo. Se borró el
    28/09/2026, cuando los tres clientes ya mandaban la cabecera. Tenía que irse
    antes del primer handle UUID de B2: en cuanto el handle deja de ser el
    correo, ese camino firma con un valor que el proveedor no reconoce, y el
    fallo sería indistinguible de un refresh token inválido.

    Sin cabecera se responde **422**, el mismo código que ya recibía quien no
    mandaba nada. Una app vieja no queda peor de lo que estaba.
    """
    token = _token_de_la_cabecera(authorization)

    if token is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=t("auth.missing_authorization_header", locale),
        )

    payload = verificar_access_token_para_refresco(token)
    usuario = db.query(User).filter(User.cognito_sub == payload["sub"]).first()
    # 401 y no 404: este endpoint es público, así que distinguir «ese sub no
    # existe» de «ese refresh token no vale» sería un oráculo sobre quién tiene
    # cuenta.
    if usuario is None or not usuario.external_id:
        logger.warning("auth.refresh.sub_sin_fila")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=t("auth.token_refresh_failed", locale),
        )
    # Mismo 401: un usuario desactivado no renueva aunque el proveedor no se
    # haya enterado todavía (ver `deps._exigir_usuario_activo`).
    if usuario.status != UserStatus.ACTIVE.value:
        logger.warning("auth.refresh.usuario_inactivo")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=t("auth.token_refresh_failed", locale),
        )
    return usuario


@router.post(
    "/refresh", response_model=RefreshTokenResponse, status_code=status.HTTP_200_OK
)
def refresh_token(
    request: RefreshTokenRequest,
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(default=None),
    idp: IdentityProvider = Depends(get_identity_provider),
    locale: str = Depends(get_request_locale),
):
    """
    Renueva el access token y el id token usando un refresh token válido.

    Proceso:
    1. Recibe el refresh token, y la identidad en la cabecera `Authorization`
       —el access token que el cliente ya tiene, **aunque esté vencido**—
    2. Resuelve la fila del usuario y toma su `external_id` como handle
    3. Llama a `GetTokensFromRefreshToken` de Cognito (no `REFRESH_TOKEN_AUTH`,
       que la rotación de refresh tokens no admite)
    4. Retorna los nuevos access token e id token

    Notas:
    - Si el proveedor devuelve un refresh token nuevo —rotación—, se reenvía al
      cliente en `refresh_token`. Hoy este pool no rota y el campo sale `null`
    - Este endpoint NO requiere autenticación (es público): la cabecera se usa
      como prueba de identidad, no como autorización, y por eso se admite
      vencida
    - El campo `email` del cuerpo, que era el camino heredado, **ya no existe**
      desde el 28/09/2026. Un cuerpo que todavía lo traiga no falla: sobra y se
      ignora

    Códigos de error:
    - 401: Refresh token inválido, expirado o revocado, o cabecera no válida
    - 422: No vino la cabecera Authorization
    - 429: Cognito limitó la renovación; el refresh token sigue valiendo
    - 500: Error al renovar los tokens en Cognito

    `idp` se sobreescribe con el proveedor de la marca de la fila resuelta —
    la misma de la que sale `handle`— en vez del proveedor por defecto
    inyectado aquí.
    """

    usuario = _usuario_para_renovar(
        authorization=authorization,
        db=db,
        locale=locale,
    )
    handle = usuario.external_id
    huellas = {
        "usuario": _huella(str(usuario.id)),
        "sesion": _huella(request.refresh_token),
    }

    if usuario.brand_account_id:
        idp = _proveedor_para_usuario(db, usuario.brand_account_id)

    # 1️⃣ Pedirle al proveedor una sesión nueva
    try:
        sesion = idp.renovar(
            handle=handle,
            refresh_token=request.refresh_token,
        )

        access_token = sesion.access_token
        id_token = sesion.id_token
        expires_in = sesion.expires_in
        # Con la rotación activada, Cognito devuelve un refresh token nuevo y
        # el anterior caduca tras el periodo de gracia. Si no se reenvía, el
        # cliente se queda con el viejo y acaba en la pantalla de login sin
        # nada en los logs que lo explique.
        nuevo_refresh_token = sesion.refresh_token

        logger.info(
            "auth.refresh.success",
            extra={**huellas, "rotado": nuevo_refresh_token is not None},
        )

    except AutenticacionIncompleta:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=t("auth.token_refresh_failed", locale),
        )
    except CredencialesInvalidas as e:
        if not e.mensaje:
            # Sin mensaje del proveedor es la respuesta vacía, no un rechazo.
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=t("auth.token_refresh_failed", locale),
            )
        logger.warning(
            "auth.refresh.rejected",
            extra={**huellas, "error_code": e.codigo},
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=t("auth.refresh_token_invalid", locale, message=e.mensaje),
        )
    except ErrorDeIdentidad as e:
        logger.warning(
            "auth.refresh.identity_failed",
            extra={**huellas, "error_code": e.codigo},
        )

        if isinstance(e, ParametroInvalido):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=t("auth.invalid_parameters", locale, message=e.mensaje),
            )
        elif isinstance(e, ProveedorSaturado):
            # El refresh token sigue valiendo: es un «más tarde», no un rechazo,
            # y tampoco un fallo del servidor.
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=t("auth.too_many_refreshes", locale),
                headers={"Retry-After": "30"},
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=t(
                    "auth.refresh_token_error",
                    locale,
                    code=e.codigo,
                    message=e.mensaje,
                ),
            )

    # 2️⃣ Retornar los nuevos tokens
    return RefreshTokenResponse(
        access_token=access_token,
        id_token=id_token,
        token_type="Bearer",
        expires_in=expires_in,
        refresh_token=nuevo_refresh_token,
    )


# ------------------------------------------
# Logout - Cerrar sesión del usuario actual
# ------------------------------------------
@router.post("/logout", response_model=LogoutResponse, status_code=status.HTTP_200_OK)
def logout_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_full_aunque_suspendida),
    store=Depends(get_scope_store),
    idp: IdentityProvider = Depends(get_identity_provider),
    locale: str = Depends(get_request_locale),
):
    """
    Cierra la sesión del usuario actual en AWS Cognito.

    Proceso:
    1. Obtiene el access token del header Authorization
    2. Llama a global_sign_out de Cognito para invalidar todas las sesiones del usuario
    3. Retorna mensaje de éxito

    Este endpoint invalida:
    - Todos los access tokens del usuario
    - Todos los ID tokens del usuario
    - El refresh token ya no podrá usarse para obtener nuevos tokens

    Códigos de error:
    - 401: Token inválido o expirado
    - 500: Error al cerrar sesión en Cognito

    Nota: Este endpoint requiere autenticación (Bearer token en el header Authorization)

    `idp` se sobreescribe con el proveedor de la marca de `current_user`, no
    el proveedor por defecto inyectado aquí — mismo motivo que en
    `change_password`.
    """
    if current_user.brand_account_id:
        idp = _proveedor_para_usuario(db, current_user.brand_account_id)

    # Se revoca ANTES de llamar a Cognito: si Cognito falla, la sesión del plano
    # de datos ya está cortada. Al revés, un fallo aquí dejaría un data token
    # vivo tras un logout aparentemente correcto.
    revoke_sessions_for_user(store, current_user.id)

    # 1️⃣ Obtener el access token del header Authorization
    access_token = credentials.credentials

    # 2️⃣ Revocar la sesión en el proveedor
    try:
        idp.revocar_sesiones(access_token=access_token)

        record_session_delta(-1)
        logger.info(
            "auth.logout.success",
            extra={"user_id": str(current_user.id)},
        )

    except ErrorDeIdentidad as e:
        logger.warning(
            "auth.logout.identity_failed",
            extra={"user_id": str(current_user.id), "error_code": e.codigo},
        )

        if isinstance(e, CredencialesInvalidas):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=t("auth.token_invalid_or_expired", locale),
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=t(
                    "auth.logout_error",
                    locale,
                    code=e.codigo,
                    message=e.mensaje,
                ),
            )

    # 3️⃣ Retornar mensaje de éxito
    return LogoutResponse(message=t("auth.logout_success", locale))


# ------------------------------------------
# Token interno PASETO — ENDPOINT ELIMINADO el 22/09/2026
# ------------------------------------------
#
# Aqui vivia `POST /auth/internal`, que firmaba un PASETO de servicio con
# `service` y `role` a eleccion de quien llamara, hasta 720 horas de validez,
# y como unica autorizacion `get_current_user`: un token de Cognito valido.
#
# Es decir: **cualquiera con sesion en Nexus se acuñaba un GAC_ADMIN de
# treinta dias** y entraba en todo `/internal/*`. Comprobado por ejecucion.
# Eso ademas hacia esquivable el arreglo de la v1.36.0, que cerro
# `/internal/*` a solo-PASETO: de poco sirve exigir PASETO si cualquiera
# puede fabricarse uno.
#
# Se borra en vez de restringirse porque **no lo llamaba nadie**: cero
# referencias en los nueve repositorios. GAC firma sus propios tokens con
# `create_app_token` (gac-api), detras de `require_roles(["admin"])`, y esa
# es la via legitima. Lo unico que lo mencionaba era documentacion vieja
# —incluida una advertencia que pedia no exponerlo y que ningun codigo
# sostenia— ya corregida.
#
# Para emitir un token de operacion a mano: entrar en GAC como admin.
#
# Registro completo en `docs/security/plano-de-control-abierto.md`.


# ------------------------------------------
# Data token - Credencial del plano de datos (Fase 1)
# ------------------------------------------
@router.post(
    "/data-token",
    response_model=DataTokenResponse,
    status_code=status.HTTP_200_OK,
)
def issue_data_token(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user_full),
    issuer=Depends(get_data_token_issuer),
    store=Depends(get_scope_store),
    locale: str = Depends(get_request_locale),
):
    """
    Emite una credencial de lectura para el plano de datos (siscom-api).

    **Por qué un endpoint propio y no solo el login:** el alcance cambia en
    caliente —se asigna una unidad, se abre una ventana de visibilidad— y
    `/auth/refresh` renueva contra Cognito sin pasar por aquí. Si el data token
    solo naciera en el login, caducaría a mitad de sesión sin forma de renovarlo
    salvo volviendo a autenticarse.

    **Qué lleva el token:** un `scope_ref` opaco y una ventana temporal. Nada de
    identidad: siscom-api no puede aprender de él a qué cliente pertenece quien
    lo presenta.

    **Sin efecto secundario:** emitir no revoca los data tokens anteriores del
    mismo usuario, así que dos clientes suyos pueden renovar a la vez. Lo que
    hace que estrechar permisos surta efecto ya es la revocación desde el ORM
    (`app/services/session_revocation.py`).

    Responde 503 si falta la clave de firma, Valkey o el secreto del índice de
    revocación: no se emiten credenciales que no se puedan revocar.

    **Revocaciones pendientes (NEXUS-S3-05f):** antes de emitir se vacían las
    filas de `revocation_outbox` de este usuario (y solo las suyas). Si le
    queda alguna —Valkey sigue sin responder, u otro worker la tiene tomada—,
    responde 503 sin emitir: un token nuevo no puede nacer mientras su última
    revocación no ha llegado a Valkey. Las pendientes de otros usuarios no
    bloquean esta emisión.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from app.services.access_control import subject_for_user
    from app.services.data_token_issuance import issue_for_subject
    from app.services.revocation_outbox import pendientes_antes_de_emitir
    from app.services.scope_store import (
        RevocationIndexNotConfigured,
        ScopeStoreUnavailable,
    )
    from app.utils.data_token import DataTokenKeyNotConfigured

    try:
        pendientes = pendientes_antes_de_emitir(
            current_user.id, bind=db.get_bind(), store=store
        )
    except SQLAlchemyError as exc:
        logger.error(
            "auth.data_token.revocation_pending",
            extra={"user_id": str(current_user.id), "error_type": type(exc).__name__},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=t("auth.data_service_unavailable", locale),
        ) from exc
    if pendientes:
        logger.error(
            "auth.data_token.revocation_pending",
            extra={"user_id": str(current_user.id), "pending": pendientes},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=t("auth.data_service_unavailable", locale),
        )

    try:
        issued = issue_for_subject(
            db,
            subject=subject_for_user(current_user),
            subject_id=current_user.id,
            issuer=issuer,
            store=store,
        )
    except (
        DataTokenKeyNotConfigured,
        ScopeStoreUnavailable,
        RevocationIndexNotConfigured,
        SQLAlchemyError,
    ) as exc:
        logger.error(
            "auth.data_token.unavailable",
            extra={"user_id": str(current_user.id), "error_type": type(exc).__name__},
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=t("auth.data_service_unavailable", locale),
        ) from exc

    return DataTokenResponse(
        token=issued.token,
        expires_at=issued.expires_at,
        expires_in=int((issued.expires_at - issued.issued_at).total_seconds()),
    )
