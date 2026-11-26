import hmac
import json
import logging
import os
import re
import sys
import unicodedata
from datetime import datetime
from functools import wraps
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from sqlalchemy import func, or_, text
from werkzeug.exceptions import NotFound

from auth import (
    ROLE_DEFINITIONS,
    can,
    current_user,
    effective_roles,
    ensure_initial_data,
    hash_password,
    login_required,
    permission_required,
    rbac_schema_ready,
    record_auth_audit,
    roles_required,
    shared_rbac_enabled,
    sync_user_roles,
    verify_password,
)
from config import APP_ROOT, BASE_DIR, Config, EXPORTS_DIR, LOGS_DIR
from database import SessionLocal, init_db
from models import (
    ErpUserRole,
    InventoryCount,
    LabelPrintJob,
    Movement,
    SKU,
    StockBalance,
    User,
    now_utc,
)
from portal_sso import consume_ticket, enabled as portal_sso_enabled, normalize_next, portal_login_url, portal_logout_url
from purchase_report import build_purchase_inspection_report
from timezone_utils import format_sao_paulo
from services.backup_service import create_backup
from services.etiqueta_service import (
    create_label_job,
    prepare_label_job_file,
    print_label_job,
    print_zpl,
    render_label_zpl,
    save_zpl_file,
    zpl_for_quantity,
)
from services.excel_service import (
    create_template_files,
    export_inventory_preview,
    export_inventory_report,
    export_movements_report,
    export_pending_commitments_report,
    export_stock_report,
    import_commitments_from_excel,
    import_inventory_balance_additions_from_excel,
    import_inventory_counts_from_excel,
    import_label_jobs_from_excel,
    import_consumption_from_excel,
    import_mass_material_movements,
    import_pending_commitment_consumptions,
    label_queue_summary,
    mass_material_rows_from_form,
    parse_mass_materials_from_excel,
    parse_commitment_corrections_from_excel,
    parse_pending_commitment_consumptions_from_excel,
    skip_preparation_rows_for_consumption,
)
from services.cadastro_supabase_service import (
    status as cadastro_supabase_status,
    sync_catalog_from_cadastro,
    sync_skus_from_cadastro,
)
from services.estoque_service import (
    allocate_shared_commitment_to_work_order,
    adjust_balance_to_count,
    append_manual_entry_exception,
    build_backflush_preview,
    close_inventory_and_adjust,
    dashboard_movement_cache,
    delete_movement,
    cancel_movement,
    decimal_to_str,
    get_active_inventory_session,
    get_setting,
    get_setting_bool,
    get_sku_by_code,
    inventory_stats,
    normalize_sku,
    open_inventory_session,
    optional_decimal_to_str,
    movement_available_snapshots,
    pending_commitment_for_movement,
    pending_commitments_by_sku,
    parse_backflush_rows,
    register_consumption_from_commitment,
    register_commitment_for_work_orders,
    register_movement,
    register_entry_with_backflush,
    resolve_movement_context,
    reset_operational_data,
    save_inventory_count,
    set_setting,
    to_decimal,
    to_optional_decimal,
    create_or_update_sku,
)
from services.commitment_correction_service import (
    apply_commitment_corrections,
    preview_commitment_corrections,
)
from services.erp_service import (
    active_work_orders,
    cancel_purchase_order,
    cancel_purchase_order_by_idempotency_key,
    close_purchase_order_by_idempotency_key,
    close_purchase_order_financial,
    close_purchase_order_technical,
    confirm_receipt,
    correct_purchase_order_number,
    create_purchase_order,
    explode_confirmed_receipt_bom,
    pending_receipt_orders,
    pending_purchase_order_lines_by_sku,
    purchase_order_financial_detail,
    purchase_orders_dashboard,
    receipt_reversal_detail,
    reopen_purchase_order_technical,
    register_purchase_order_financial_entry,
    reverse_receipt,
    sync_legacy_purchase_order,
    work_order_materials,
)
from services.production_order_service import (
    cancel_production_order,
    commit_production_order,
    complete_production_order,
    create_production_order,
    list_production_orders,
    production_order_detail,
)
from services.work_order_needs_service import calculate_work_order_needs


app = Flask(
    __name__,
    template_folder=str(APP_ROOT / "templates"),
    static_folder=str(APP_ROOT / "static"),
)
app.config.from_object(Config)


def configure_logging():
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOGS_DIR / "app.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    handler.setLevel(logging.ERROR)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    app.logger.addHandler(handler)
    app.logger.setLevel(logging.INFO)


configure_logging()
init_db()
ensure_initial_data()

# Explicit release configuration, not a balance initialization. No historical
# receipt is recalculated; new external SKUs appear in the existing PCP hub.
from services.external_stock import provision_configured_items
with SessionLocal() as external_setup_db:
    provision_configured_items(external_setup_db)
    external_setup_db.commit()


def erp_feature_enabled():
    """The new cross-module flow remains opt-in until the cutover."""
    return os.environ.get("ERP_FEATURE_FLAG", "false").strip().lower() in {"1", "true", "yes", "sim", "on"}


def feature_enabled(name, default=False):
    value = os.environ.get(name, "true" if default else "false")
    return value.strip().lower() in {"1", "true", "yes", "sim", "on"}


def po_suggestion_enabled():
    return feature_enabled("ERP_PO_SUGGESTION_ENABLED", False)


def movement_context_feature_enabled():
    return feature_enabled("ERP_MOVEMENT_CONTEXT_ENABLED", False)


def erp_feature_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if erp_feature_enabled():
            return view(*args, **kwargs)
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "Integração ERP desativada pela feature flag."}), 404
        return "Integração ERP desativada pela feature flag.", 404
    return wrapped


@app.teardown_appcontext
def remove_session(exception=None):
    SessionLocal.remove()


@app.context_processor
def inject_globals():
    user = current_user()
    return {
        "current_user": user,
        "can": lambda permission: can(user, permission),
        "effective_roles": sorted(effective_roles(user)) if user else [],
        "shared_rbac_enabled": shared_rbac_enabled(),
        "erp_feature_enabled": erp_feature_enabled(),
        "movement_context_enabled": movement_context_feature_enabled(),
        "po_suggestion_enabled": po_suggestion_enabled(),
        "production_orders_url": f"{Config.ERP_SUPRIMENTOS_URL}/erp/ordens-producao",
        "work_order_tracking_url": f"{Config.ERP_SUPRIMENTOS_URL}/erp/gestao-os?view=ACTIVE",
        "fmt_qty": decimal_to_str,
        "fmt_min": optional_decimal_to_str,
        "movement_label": movement_label,
        "direct_print_available": direct_print_available(),
        "print_mode": request_print_mode(),
        "database_label": "SQLite local" if Config.SQLALCHEMY_DATABASE_URI.startswith("sqlite") else "Supabase Postgres",
        "deployment_label": "Sistema local" if Config.SQLALCHEMY_DATABASE_URI.startswith("sqlite") else "Sistema online mobile",
    }


@app.template_filter("dt")
def format_datetime(value):
    return format_sao_paulo(value)


@app.template_filter("qty")
def format_qty(value):
    return decimal_to_str(value or 0)


@app.errorhandler(Exception)
def handle_exception(exc):
    app.logger.exception("Erro nao tratado: %s", exc)
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": str(exc)}), 500
    flash(f"Erro inesperado: {exc}", "danger")
    return redirect(url_for("dashboard") if session.get("user_id") else url_for("login"))


@app.errorhandler(NotFound)
def handle_not_found(exc):
    if request.path == "/favicon.ico":
        return "", 204
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Rota nao encontrada."}), 404
    flash("Pagina nao encontrada. Voltei para a tela inicial.", "warning")
    return redirect(url_for("dashboard") if session.get("user_id") else url_for("login"))


def db():
    return SessionLocal()


def direct_print_available():
    return sys.platform.startswith("win")


def is_mobile_request():
    user_agent = request.headers.get("User-Agent", "").lower()
    mobile_tokens = ("android", "iphone", "ipad", "ipod", "mobile", "windows phone")
    return any(token in user_agent for token in mobile_tokens)


def request_print_mode():
    if is_mobile_request():
        return "none"
    if direct_print_available():
        return "server"
    return "bridge"


def direct_print_unavailable_message():
    return (
        "Impressao direta Zebra so funciona no Windows local com a impressora instalada. "
        "No Render pelo desktop, mantenha o app local aberto para usar a ponte de impressao."
    )


def local_bridge_unavailable_message():
    return (
        "Ponte local nao encontrada. Abra o app local ou o .exe no computador conectado a Zebra "
        "e tente imprimir novamente pelo desktop."
    )


def bridge_origin_allowed(origin):
    if not origin:
        return True
    parsed = urlsplit(origin)
    host = (parsed.hostname or "").lower()
    if host in {"127.0.0.1", "localhost"}:
        return True
    if host.endswith(".onrender.com"):
        return True
    configured = [item.strip().lower().rstrip("/") for item in os.environ.get("ESTOQUE_PRINT_BRIDGE_ORIGINS", "").split(",") if item.strip()]
    return origin.lower().rstrip("/") in configured


def add_bridge_cors_headers(response):
    origin = request.headers.get("Origin", "")
    if bridge_origin_allowed(origin):
        response.headers["Access-Control-Allow-Origin"] = origin or "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Requested-With"
        response.headers["Access-Control-Max-Age"] = "600"
    return response


def configured_printer_name(database):
    return get_setting(database, "default_printer_name", Config.DEFAULT_PRINTER_NAME) or Config.DEFAULT_PRINTER_NAME


def user_can_export(database, user):
    if not user:
        return False
    if not can(user, "estoque.reports.view"):
        return False
    return can(user, "estoque.settings.manage") or get_setting_bool(
        database,
        "operator_can_export",
        True,
    )


def can_print_sku(database, sku, user):
    if sku.active:
        return True
    return bool(
        user
        and can(user, "estoque.settings.manage")
        and get_setting_bool(database, "admin_can_print_inactive_sku", False)
    )


def flash_local_update_result(label, result, success_category="success"):
    if result.get("skipped") and result.get("ok"):
        flash(f"{label}: cadastro online sem alteracoes recentes para sincronizar.", "info")
        return
    if result.get("errors"):
        flash(f"{label}: atualizacao cancelada.", "danger")
        for error in result["errors"][:10]:
            flash(error, "warning")
        if len(result["errors"]) > 10:
            flash(f"Mais {len(result['errors']) - 10} erros ocultos.", "warning")
        return
    if label == "CODs":
        flash(
            "CODs sincronizados pelo Cadastro Supabase: "
            f"{result.get('created', 0)} criados, "
            f"{result.get('updated', 0)} atualizados"
            f"{', ' + str(result.get('status_updated')) + ' status revisado(s)' if result.get('status_updated') else ''}"
            f"{' e ' + str(result.get('duplicates_skipped')) + ' duplicado(s) ignorado(s)' if result.get('duplicates_skipped') else ''}.",
            success_category,
        )
    else:
        flash(
            "B.O.M sincronizada pelo Cadastro Supabase: "
            f"{result.get('processed', 0)} componente(s), "
            f"{result.get('items', 0)} item(ns), "
            f"{result.get('deleted', 0)} linha(s) antiga(s) substituida(s).",
            success_category,
        )
    if result.get("warnings"):
        flash(f"{len(result['warnings'])} linha(s)/arquivo(s) ignorado(s) na atualizacao.", "warning")
        for warning in result["warnings"][:10]:
            flash(warning, "warning")
        if len(result["warnings"]) > 10:
            flash(f"Mais {len(result['warnings']) - 10} aviso(s) oculto(s).", "warning")


def refresh_local_sources_quietly(database, include_bom=False):
    try:
        sync_catalog_from_cadastro(database, include_bom=include_bom, force=False)
    except Exception as exc:
        database.rollback()
        app.logger.warning("Sincronizacao automatica com Cadastro Supabase ignorada: %s", exc)


def can_access_label_job(job, user):
    return bool(
        user
        and (
            can(user, "estoque.settings.manage")
            or job.usuario_id == user.id
        )
    )


def movement_label(tipo):
    labels = {
        "ENTRADA": "ENTRADA",
        "SAIDA": "EMPENHO",
        "EMPENHO": "EMPENHO",
        "BAIXA": "BAIXA",
        "INVENTARIO": "INVENTARIO",
        "AJUSTE": "AJUSTE",
    }
    return labels.get(tipo, tipo or "")


def is_loopback_request():
    remote_addr = request.remote_addr or ""
    return remote_addr in {"127.0.0.1", "::1", "localhost"}


def stock_rows(database, filters):
    query = database.query(SKU).outerjoin(StockBalance)
    if filters.get("sku"):
        query = query.filter(SKU.sku.ilike(f"%{filters['sku']}%"))
    if filters.get("descricao"):
        query = query.filter(SKU.descricao.ilike(f"%{filters['descricao']}%"))
    if filters.get("grupo"):
        query = query.filter(SKU.grupo.ilike(f"%{filters['grupo']}%"))
    if filters.get("categoria"):
        query = query.filter(SKU.categoria.ilike(f"%{filters['categoria']}%"))
    if filters.get("localizacao"):
        query = query.filter(SKU.localizacao.ilike(f"%{filters['localizacao']}%"))
    if filters.get("active") == "1":
        query = query.filter(SKU.active.is_(True))
    elif filters.get("active") == "0":
        query = query.filter(SKU.active.is_(False))
    if filters.get("saldo_baixo") == "1":
        query = query.filter(SKU.estoque_minimo.isnot(None))
        query = query.filter(or_(StockBalance.saldo_atual <= SKU.estoque_minimo, StockBalance.saldo_atual.is_(None)))
    rows = query.order_by(SKU.sku).all()
    pending_by_sku = pending_commitments_by_sku(database, [sku.id for sku in rows])
    for sku in rows:
        saldo_atual = to_decimal(sku.balance.saldo_atual if sku.balance else 0)
        saldo_empenhado = pending_by_sku.get(sku.id, to_decimal(0))
        sku.saldo_empenhado = saldo_empenhado
        sku.saldo_disponivel = saldo_atual - saldo_empenhado
    return rows


@app.route("/")
def index():
    if session.get("user_id"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/healthz")
def healthz():
    rbac_ready = rbac_schema_ready(db())
    payload = {
        "ok": not shared_rbac_enabled() or rbac_ready,
        "shared_rbac_enabled": shared_rbac_enabled(),
        "shared_rbac_ready": rbac_ready,
    }
    return jsonify(payload), (200 if payload["ok"] else 503)


@app.route("/login", methods=["GET", "POST"])
def login():
    if portal_sso_enabled():
        target = request.args.get("next") or url_for("dashboard")
        return redirect(portal_login_url("ESTOQUE", target))
    if request.method == "POST":
        database = db()
        if shared_rbac_enabled() and not rbac_schema_ready(database):
            flash(
                "Autorizacao compartilhada indisponivel. Aguarde a conclusao da migration.",
                "danger",
            )
            return render_template("login.html"), 503
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = database.query(User).filter_by(username=username).one_or_none()
        if user and user.active and verify_password(user.password_hash, password):
            session.clear()
            session["user_id"] = user.id
            session["auth_version"] = int(user.auth_version or 1)
            flash("Login realizado com sucesso.", "success")
            next_path = request.args.get("next", "")
            if not next_path.startswith("/") or next_path.startswith("//"):
                next_path = url_for("dashboard")
            return redirect(next_path)
        flash("Usuario ou senha invalidos.", "danger")
    return render_template("login.html")


@app.route("/_sso/consume")
def portal_sso_consume():
    """Exchange a short-lived Portal assertion for this app's own session."""
    if not portal_sso_enabled():
        return "SSO central desativado.", 404
    try:
        claims = consume_ticket(request.args.get("ticket"), "ESTOQUE")
        database = db()
        user = database.get(User, claims["uid"])
        if (
            not user
            or not user.active
            or str(user.username or "").casefold() != claims["username"].casefold()
            or int(user.auth_version or 1) != claims["auth_version"]
        ):
            raise ValueError("Usuario sem sessao valida para este modulo.")
        session.clear()
        session["user_id"] = user.id
        session["auth_version"] = int(user.auth_version or 1)
        response = redirect(normalize_next(claims.get("next"), url_for("dashboard")))
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    except ValueError as exc:
        return str(exc), 401


@app.route("/logout")
def logout():
    session.clear()
    flash("Sessao encerrada.", "info")
    if portal_sso_enabled():
        return redirect(portal_logout_url())
    return redirect(url_for("login"))


@app.route("/dashboard")
@login_required
@permission_required("estoque.dashboard.view")
def dashboard():
    database = db()
    total_active = database.query(SKU).filter(SKU.active.is_(True)).count()
    low_stock = (
        database.query(SKU)
        .outerjoin(StockBalance)
        .filter(SKU.active.is_(True))
        .filter(SKU.estoque_minimo.isnot(None))
        .filter(or_(StockBalance.saldo_atual <= SKU.estoque_minimo, StockBalance.saldo_atual.is_(None)))
        .count()
    )
    last_movements = dashboard_movement_cache(database)
    return render_template(
        "dashboard.html",
        total_active=total_active,
        low_stock=low_stock,
        last_movements=last_movements,
    )


@app.route("/usuarios", methods=["GET", "POST"])
@login_required
@permission_required("estoque.users.manage")
def users():
    database = db()
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        roles = [
            role
            for role in request.form.getlist("roles")
            if role in ROLE_DEFINITIONS
        ] or [request.form.get("role", "OPERADOR")]
        roles = [role for role in roles if role in ROLE_DEFINITIONS] or ["OPERADOR"]
        if not username or not password:
            flash("Informe usuario e senha.", "danger")
        elif database.query(User).filter_by(username=username).one_or_none():
            flash("Usuario ja existe.", "danger")
        else:
            primary_role = "ADM" if "ADMIN" in roles else roles[0]
            user = User(
                username=username,
                password_hash=hash_password(password),
                role=primary_role,
                active=True,
                auth_version=1,
            )
            database.add(user)
            database.flush()
            if rbac_schema_ready(database):
                sync_user_roles(
                    database,
                    user.id,
                    roles,
                    assigned_by=session.get("user_id"),
                )
                record_auth_audit(
                    database,
                    user_id=user.id,
                    actor_user_id=session.get("user_id"),
                    action="USER_CREATED",
                    before_data={},
                    after_data={
                        "username": username,
                        "active": True,
                        "roles": sorted(set(roles)),
                        "password_changed": True,
                    },
                )
            database.commit()
            flash("Usuario criado.", "success")
        return redirect(url_for("users"))
    rows = database.query(User).order_by(User.username).all()
    user_roles = {
        user.id: sorted(effective_roles(user, database))
        for user in rows
    }
    return render_template(
        "users.html",
        users=rows,
        user_roles=user_roles,
        can_manage_pointing="ADMIN" in effective_roles(current_user(), database) and shared_rbac_enabled(),
        role_definitions=ROLE_DEFINITIONS,
    )


POINTING_STAGES = {
    "VIDROS": "Vidros",
    "A/C": "Ar-condicionado",
    "PREP": "Preparação de peças",
    "SERRA": "Serralheria",
    "EXPE": "Expedição",
    "DESMONT": "Desmontagem",
    "ELÉTRICA": "Elétrica",
    "REVEST": "Revestimento",
    "BCO": "Banco",
    "ACESSÓRIO": "Acessórios",
    "PLOTAGEM": "Plotagem",
    "LIBERAÇÃO": "Liberação",
}
POINTING_CONFIGURED = "mes.pointing.matrix.configured"


def pointing_permission(stage):
    return "mes.pointing.stage." + "".join(
        char for char in unicodedata.normalize("NFKD", stage.lower())
        if not unicodedata.combining(char)
    ).replace("/", "_")


def save_pointing_stages(database, user_id, selected, permissions):
    records = [
        {"code": pointing_permission(stage), "description": description, "allowed": stage in selected,
         "target": user_id, "actor": session["user_id"]}
        for stage, description in POINTING_STAGES.items()
    ]
    records.append({
        "code": POINTING_CONFIGURED, "description": "Matriz de apontamento configurada",
        "allowed": True, "target": user_id, "actor": session["user_id"],
    })
    database.execute(text("""
        insert into public.erp_permissions (code, module, description, created_at)
        values (:code, 'MES', :description, now()) on conflict (code) do nothing
    """), records)
    database.execute(text("""
        insert into public.erp_user_permission_overrides
            (user_id, permission_code, allowed, reason, assigned_by, assigned_at)
        values (:target, :code, :allowed, 'Matriz de etapas do MES', :actor, now())
        on conflict (user_id, permission_code) do update set
            allowed = excluded.allowed, reason = excluded.reason,
            assigned_by = excluded.assigned_by, assigned_at = excluded.assigned_at
    """), records)
    record_auth_audit(
        database, user_id=user_id, actor_user_id=session["user_id"], action="MES_POINTING_STAGES_UPDATED",
        before_data={"configured": POINTING_CONFIGURED in permissions,
                     "stages": [stage for stage in POINTING_STAGES if pointing_permission(stage) in permissions]},
        after_data={"configured": True, "stages": sorted(selected)},
    )


@app.route("/usuarios/<int:user_id>/etapas-apontamento", methods=["GET", "POST"])
@login_required
@permission_required("estoque.users.manage")
def user_pointing_stages(user_id):
    database = db()
    if "ADMIN" not in effective_roles(current_user(), database):
        return "Acesso restrito ao administrador.", 403
    if not shared_rbac_enabled() or not rbac_schema_ready(database):
        return "A configuração requer usuários compartilhados.", 409
    account_query = database.query(User).filter_by(id=user_id, active=True)
    if request.method == "POST":
        account_query = account_query.with_for_update()
    account = account_query.one_or_none()
    roles = effective_roles(account, database) if account else set()
    if "APONTAMENTO" not in roles or "ADMIN" in roles:
        return "Selecione uma conta ativa com perfil Apontamento.", 404
    permissions = set(database.execute(text("""
        select permission_code from public.erp_user_permission_overrides
        where user_id = :target and allowed
    """), {"target": user_id}).scalars())
    if request.method == "GET":
        return render_template(
            "user_pointing_stages.html", account=account, stages=POINTING_STAGES,
            configured=POINTING_CONFIGURED in permissions,
            allowed={stage for stage in POINTING_STAGES if pointing_permission(stage) in permissions},
        )

    origin = urlsplit(request.headers.get("Origin", ""))
    if origin.scheme not in {"http", "https"} or origin.netloc != request.host:
        return "Origem inválida.", 403
    selected = set(request.form.getlist("stages"))
    if not selected.issubset(POINTING_STAGES):
        return "Etapa inválida.", 400
    save_pointing_stages(database, user_id, selected, permissions)
    database.commit()
    flash("Etapas de apontamento salvas.", "success")
    return redirect(url_for("user_pointing_stages", user_id=user_id), code=303)


@app.route("/usuarios/acessos-em-massa", methods=["GET", "POST"])
@login_required
@permission_required("estoque.users.manage")
def bulk_pointing_access():
    database = db()
    if "ADMIN" not in effective_roles(current_user(), database):
        return "Acesso restrito ao administrador.", 403
    if not shared_rbac_enabled() or not rbac_schema_ready(database):
        return "A configuração requer usuários compartilhados.", 409
    def render_editor():
        accounts = []
        for account in database.query(User).filter_by(active=True).order_by(User.username).all():
            roles = effective_roles(account, database)
            if "ADMIN" not in roles:
                accounts.append({"username": account.username, "roles": sorted(roles)})
        return render_template("bulk_pointing_access.html", stages=POINTING_STAGES, accounts=accounts)

    if request.method == "GET":
        return render_editor()
    origin = urlsplit(request.headers.get("Origin", ""))
    if origin.scheme not in {"http", "https"} or origin.netloc != request.host:
        return "Origem inválida.", 403

    def invalid(message):
        if request.accept_mimetypes.best == "application/json":
            return jsonify(error=message), 400
        flash(message, "danger")
        return render_editor(), 400

    lines = [line for line in request.form.get("batch", "").splitlines() if line.strip()]
    if not 1 <= len(lines) <= 50:
        return invalid("Informe de 1 a 50 usuários por lote.")
    existing = {}
    for account in database.query(User).order_by(User.id).with_for_update().all():
        existing.setdefault(account.username.casefold(), []).append(account)
    batch = []
    targets = set()
    edited = set()
    for number, line in enumerate(lines, 1):
        fields = line.split("\t")
        if len(fields) != 4:
            return invalid(f"Linha {number}: informe as quatro colunas separadas por tabulação.")
        current, login, password, raw_stages = (field.strip() for field in fields)
        if not re.fullmatch(r"[a-zA-Z0-9_.@-]{1,80}", login):
            return invalid(f"Linha {number}: informe um novo login válido.")
        if password and not re.fullmatch(r"[a-z0-9]{4}", password):
            return invalid(f"Linha {number}: a senha inicial deve ter quatro letras minúsculas ou números.")
        selected = {code.strip() for code in raw_stages.split(",") if code.strip()}
        if not selected.issubset(POINTING_STAGES):
            return invalid(f"Linha {number}: informe códigos de etapa válidos.")
        account = None
        roles = set()
        if current:
            matches = existing.get(current.casefold(), [])
            account = next((item for item in matches if item.username == current), None)
            if account is None and len(matches) == 1:
                account = matches[0]
            roles = effective_roles(account, database) if account else set()
            if account is None or not account.active or "ADMIN" in roles or account.id in edited:
                return invalid(f"Linha {number}: a conta atual precisa ser ativa, única e sem perfil ADMIN.")
            edited.add(account.id)
        elif not password or not selected:
            return invalid(f"Linha {number}: uma conta nova precisa de senha inicial e etapas.")
        key = login.casefold()
        if key in targets or any(item is not account for item in existing.get(key, [])):
            return invalid(f"Linha {number}: o login de destino está em uso ou repetido.")
        targets.add(key)
        batch.append((account, roles, login, password, selected))

    actor = session["user_id"]
    for account, roles, login, password, selected in batch:
        created = account is None
        before = {} if created else {"username": account.username, "roles": sorted(roles)}
        next_roles = roles | {"APONTAMENTO"} if selected else roles
        credentials_changed = created or account.username != login or bool(password)
        if created:
            account = User(username=login, password_hash=hash_password(password),
                           role="APONTAMENTO", active=True, auth_version=1)
            database.add(account)
            database.flush()
        else:
            account.username = login
            if password:
                account.password_hash = hash_password(password)
            if credentials_changed or next_roles != roles:
                account.auth_version = int(account.auth_version or 1) + 1
        if next_roles != roles:
            sync_user_roles(database, account.id, next_roles, assigned_by=actor)
        if selected:
            permissions = set(database.execute(text("""
                select permission_code from public.erp_user_permission_overrides
                where user_id = :target and allowed
            """), {"target": account.id}).scalars())
            save_pointing_stages(database, account.id, selected, permissions)
        record_auth_audit(
            database, user_id=account.id, actor_user_id=actor, action="MES_POINTING_BULK_USER_SAVED",
            before_data=before, after_data={"username": login, "roles": sorted(next_roles),
                                            "password_changed": bool(password)},
        )
    database.commit()
    flash(f"{len(batch)} conta(s) salva(s).", "success")
    if request.accept_mimetypes.best == "application/json":
        return jsonify(redirect=url_for("users"))
    return redirect(url_for("users"), code=303)


@app.route("/usuarios/<int:user_id>/editar", methods=["POST"])
@login_required
@permission_required("estoque.users.manage")
def edit_user(user_id):
    database = db()
    user = database.get(User, user_id)
    if not user:
        flash("Usuario nao encontrado.", "danger")
        return redirect(url_for("users"))

    username = request.form.get("username", "").strip()
    roles = [
        role
        for role in request.form.getlist("roles")
        if role in ROLE_DEFINITIONS
    ]
    active = bool(request.form.get("active"))
    password = request.form.get("password", "")
    if not username or not roles:
        flash("Informe usuario e ao menos um perfil.", "danger")
        return redirect(url_for("users"))
    duplicate = (
        database.query(User)
        .filter(User.username == username, User.id != user.id)
        .one_or_none()
    )
    if duplicate:
        flash("Ja existe outro usuario com esse nome.", "danger")
        return redirect(url_for("users"))
    if user.id == session.get("user_id") and not active:
        flash("Voce nao pode inativar o proprio usuario.", "danger")
        return redirect(url_for("users"))

    current_roles = effective_roles(user, database)
    before_data = {
        "username": user.username,
        "active": bool(user.active),
        "roles": sorted(current_roles),
        "password_changed": False,
    }
    if "ADMIN" in current_roles and ("ADMIN" not in roles or not active):
        other_admins = (
            database.query(ErpUserRole.user_id)
            .join(User, User.id == ErpUserRole.user_id)
            .filter(
                ErpUserRole.role_code == "ADMIN",
                ErpUserRole.user_id != user.id,
                User.active.is_(True),
            )
            .count()
            if rbac_schema_ready(database)
            else database.query(User)
            .filter(
                User.id != user.id,
                User.active.is_(True),
                User.role == "ADM",
            )
            .count()
        )
        if not other_admins:
            flash("Mantenha ao menos um ADMIN ativo.", "danger")
            return redirect(url_for("users"))

    user.username = username
    user.active = active
    user.role = "ADM" if "ADMIN" in roles else roles[0]
    if password:
        user.password_hash = hash_password(password)
    user.auth_version = int(user.auth_version or 1) + 1
    if rbac_schema_ready(database):
        sync_user_roles(
            database,
            user.id,
            roles,
            assigned_by=session.get("user_id"),
        )
        record_auth_audit(
            database,
            user_id=user.id,
            actor_user_id=session.get("user_id"),
            action="USER_UPDATED",
            before_data=before_data,
            after_data={
                "username": username,
                "active": active,
                "roles": sorted(set(roles)),
                "password_changed": bool(password),
            },
        )
    database.commit()
    if user.id == session.get("user_id"):
        session["auth_version"] = user.auth_version
    flash("Usuario e acessos atualizados.", "success")
    return redirect(url_for("users"))


@app.route("/usuarios/<int:user_id>/toggle", methods=["POST"])
@login_required
@permission_required("estoque.users.manage")
def toggle_user(user_id):
    database = db()
    user = database.get(User, user_id)
    if user and user.id != session.get("user_id"):
        before_data = {
            "username": user.username,
            "active": bool(user.active),
            "roles": sorted(effective_roles(user, database)),
            "password_changed": False,
        }
        if user.active and "ADMIN" in effective_roles(user, database):
            other_admins = (
                database.query(ErpUserRole.user_id)
                .join(User, User.id == ErpUserRole.user_id)
                .filter(
                    ErpUserRole.role_code == "ADMIN",
                    ErpUserRole.user_id != user.id,
                    User.active.is_(True),
                )
                .count()
                if rbac_schema_ready(database)
                else database.query(User)
                .filter(
                    User.id != user.id,
                    User.active.is_(True),
                    User.role == "ADM",
                )
                .count()
            )
            if not other_admins:
                flash("Mantenha ao menos um ADMIN ativo.", "danger")
                return redirect(url_for("users"))
        user.active = not user.active
        user.auth_version = int(user.auth_version or 1) + 1
        if rbac_schema_ready(database):
            record_auth_audit(
                database,
                user_id=user.id,
                actor_user_id=session.get("user_id"),
                action="USER_STATUS_CHANGED",
                before_data=before_data,
                after_data={
                    **before_data,
                    "active": bool(user.active),
                },
            )
        database.commit()
        flash("Status do usuario atualizado.", "success")
    return redirect(url_for("users"))


@app.route("/configuracoes", methods=["GET", "POST"])
@login_required
@permission_required("estoque.settings.manage")
def settings():
    database = db()
    if request.method == "POST":
        set_setting(database, "allow_negative_stock", "true" if request.form.get("allow_negative_stock") else "false")
        set_setting(database, "operator_can_export", "true" if request.form.get("operator_can_export") else "false")
        set_setting(database, "admin_can_print_inactive_sku", "true" if request.form.get("admin_can_print_inactive_sku") else "false")
        set_setting(database, "default_printer_name", request.form.get("default_printer_name", "").strip())
        flash("Configuracoes salvas.", "success")
        return redirect(url_for("settings"))
    values = {
        "allow_negative_stock": get_setting_bool(database, "allow_negative_stock", False),
        "operator_can_export": get_setting_bool(database, "operator_can_export", True),
        "admin_can_print_inactive_sku": get_setting_bool(database, "admin_can_print_inactive_sku", False),
        "default_printer_name": configured_printer_name(database),
    }
    return render_template("settings.html", values=values, cadastro_status=cadastro_supabase_status())


@app.route("/skus")
@login_required
@permission_required("estoque.skus.view")
def skus():
    database = db()
    refresh_local_sources_quietly(database)
    term = request.args.get("q", "").strip()
    show_inactive = request.args.get("mostrar_inativos") == "1"
    query = database.query(SKU)
    if term:
        query = query.filter(or_(SKU.sku.ilike(f"%{term}%"), SKU.descricao.ilike(f"%{term}%")))
    if not show_inactive:
        query = query.filter(SKU.active.is_(True))
    return render_template(
        "skus.html",
        skus=query.order_by(SKU.sku).limit(500).all(),
        q=term,
        mostrar_inativos="1" if show_inactive else "",
        cadastro_status=cadastro_supabase_status(),
    )


@app.route("/atualizar_skus", methods=["POST"])
@app.route("/skus/atualizar-local", methods=["POST"])
@login_required
@permission_required("estoque.skus.manage")
def atualizar_skus_local():
    database = db()
    result = sync_skus_from_cadastro(database, force=True)
    flash_local_update_result("CODs", result)
    return redirect(request.referrer or url_for("skus"))


@app.route("/skus/novo", methods=["GET", "POST"])
@app.route("/skus/<int:sku_id>/editar", methods=["GET", "POST"])
@login_required
@permission_required("estoque.skus.manage")
def sku_form(sku_id=None):
    database = db()
    sku = database.get(SKU, sku_id) if sku_id else None
    if request.method == "POST":
        try:
            data = {
                "sku": request.form.get("sku"),
                "descricao": request.form.get("descricao"),
                "unidade": request.form.get("unidade"),
                "grupo": request.form.get("grupo"),
                "categoria": request.form.get("categoria"),
                "localizacao": request.form.get("localizacao"),
                "estoque_minimo": request.form.get("estoque_minimo"),
                "active": bool(request.form.get("active")),
            }
            if sku:
                existing = get_sku_by_code(database, data["sku"])
                if existing and existing.id != sku.id:
                    raise ValueError("COD ja cadastrado.")
                sku.sku = normalize_sku(data["sku"])
                sku.descricao = data["descricao"].strip()
                sku.unidade = data["unidade"].strip() or None
                sku.grupo = data["grupo"].strip() or None
                sku.categoria = data["categoria"].strip() or None
                sku.localizacao = data["localizacao"].strip() or None
                sku.estoque_minimo = to_optional_decimal(data["estoque_minimo"])
                sku.active = data["active"]
                database.commit()
            else:
                create_or_update_sku(database, data)
            flash("COD salvo com sucesso.", "success")
            return redirect(url_for("skus"))
        except Exception as exc:
            database.rollback()
            flash(str(exc), "danger")
    return render_template("sku_form.html", sku=sku)


@app.route("/skus/importar", methods=["GET", "POST"])
@login_required
@permission_required("estoque.skus.manage")
def import_skus():
    database = db()
    if request.method == "POST":
        result = sync_skus_from_cadastro(database, force=True)
        flash_local_update_result("CODs", result)
        return redirect(url_for("import_skus"))
    return render_template("import_skus.html", cadastro_status=cadastro_supabase_status())


@app.route("/estoque")
@login_required
@permission_required("estoque.stock.view")
def stock():
    database = db()
    filters = {
        "sku": request.args.get("sku", "").strip(),
        "descricao": request.args.get("descricao", "").strip(),
        "grupo": request.args.get("grupo", "").strip(),
        "categoria": request.args.get("categoria", "").strip(),
        "localizacao": request.args.get("localizacao", "").strip(),
        "saldo_baixo": request.args.get("saldo_baixo", ""),
        "active": request.args.get("active", "1"),
    }
    return render_template("stock.html", rows=stock_rows(database, filters), filters=filters, can_export=user_can_export(database, current_user()))


@app.route("/estoque/exportar")
@login_required
@permission_required("estoque.reports.view")
def export_stock():
    database = db()
    user = current_user()
    if not user_can_export(database, user):
        flash("Exportacao nao permitida para seu perfil.", "danger")
        return redirect(url_for("stock"))
    filters = dict(request.args)
    path = export_stock_report(database, user, filters)
    return send_file(path, as_attachment=True)


@app.route("/entrada", methods=["GET", "POST"])
@login_required
@permission_required("estoque.entry.create")
def entrada():
    database = db()
    refresh_local_sources_quietly(database, include_bom=True)
    sku = None
    sku_code = request.args.get("sku", "").strip()
    backflush = None
    po_prompt = None
    entry_draft = {}
    idempotency_key = (
        str(request.form.get("idempotency_key") or "").strip()
        or f"stock-entry:{uuid4()}"
    )
    if request.method == "POST":
        try:
            sku = get_sku_by_code(database, request.form.get("sku"), active_only=True)
            if not sku:
                raise ValueError("COD nao cadastrado ou inativo. Entrada bloqueada.")
            quantidade = request.form.get("quantidade")
            documento = request.form.get("documento", "")
            observacao = request.form.get("observacao", "")
            entry_origin = str(request.form.get("entry_origin") or "").strip().upper()
            manual_reason = str(request.form.get("manual_reason") or "").strip()
            po_candidates = []
            if po_suggestion_enabled() and erp_feature_enabled():
                po_candidates = pending_purchase_order_lines_by_sku(
                    database,
                    sku_id=sku.id,
                    sku_code=sku.sku,
                )
            if po_candidates:
                if entry_origin not in {"PURCHASE_ORDER", "MANUAL"}:
                    entry_draft = {
                        "sku": sku.sku,
                        "quantidade": quantidade,
                        "documento": documento,
                        "observacao": observacao,
                        "idempotency_key": idempotency_key,
                    }
                    po_prompt = {"candidates": po_candidates}
                    return render_template(
                        "movement_form.html",
                        mode="entrada",
                        sku=sku,
                        sku_code=sku.sku,
                        backflush=None,
                        po_prompt=po_prompt,
                        entry_draft=entry_draft,
                        idempotency_key=idempotency_key,
                    )
                if entry_origin == "PURCHASE_ORDER":
                    selected_line_id = str(
                        request.form.get("purchase_order_line_id") or ""
                    ).strip()
                    selected = next(
                        (
                            row
                            for row in po_candidates
                            if str(row["purchase_order_line_id"]) == selected_line_id
                        ),
                        None,
                    )
                    if not selected:
                        raise ValueError(
                            "Selecione uma linha pendente valida da O.C. sugerida."
                        )
                    flash(
                        "O item possui O.C. pendente. Confirme a entrada pela "
                        "Inspecao de Recebimento para atualizar pedido e saldo uma unica vez.",
                        "warning",
                    )
                    return redirect(
                        url_for(
                            "erp_receipts_screen",
                            order_id=selected["purchase_order_id"],
                            line_id=selected["purchase_order_line_id"],
                            quantity=quantidade,
                            sku=sku.sku,
                            document=documento,
                        )
                    )
                if not manual_reason:
                    raise ValueError(
                        "Informe o motivo para registrar entrada direta sem vincular "
                        "a O.C. pendente."
                    )
                observacao = append_manual_entry_exception(observacao, manual_reason)
            if request.form.get("confirm_backflush") == "1":
                component_rows = parse_backflush_rows(
                    database,
                    request.form.getlist("component_sku"),
                    request.form.getlist("component_quantidade"),
                )
                register_entry_with_backflush(
                    database,
                    sku,
                    quantidade,
                    session["user_id"],
                    component_rows,
                    documento=documento,
                    observacao=observacao,
                    allow_negative=get_setting_bool(database, "allow_negative_stock", False),
                    idempotency_key=idempotency_key,
                )
                total_consumed = sum((row["quantidade"] for row in component_rows), to_decimal(0))
                flash(
                    f"Entrada registrada com backflush: {len(component_rows)} componente(s), "
                    f"total consumido {decimal_to_str(total_consumed)}.",
                    "success",
                )
                return redirect(url_for("entrada"))

            bom_rows = build_backflush_preview(database, sku, quantidade)
            if bom_rows:
                backflush = {
                    "quantidade": quantidade,
                    "documento": documento,
                    "observacao": observacao,
                    "entry_origin": entry_origin,
                    "manual_reason": manual_reason,
                    "idempotency_key": idempotency_key,
                    "components": bom_rows,
                }
                flash("Item com B.O.M cadastrada. Confirme o consumo dos componentes.", "warning")
                return render_template(
                    "movement_form.html",
                    mode="entrada",
                    sku=sku,
                    sku_code=sku.sku,
                    backflush=backflush,
                    po_prompt=None,
                    entry_draft={},
                    idempotency_key=idempotency_key,
                )

            register_movement(
                database,
                sku,
                "ENTRADA",
                quantidade,
                session["user_id"],
                documento=documento,
                observacao=observacao,
                source_type="MANUAL_ENTRY",
                idempotency_key=idempotency_key,
            )
            flash("Entrada registrada com sucesso.", "success")
            return redirect(url_for("entrada"))
        except Exception as exc:
            database.rollback()
            flash(str(exc), "danger")
            sku_code = request.form.get("sku", "")
    if sku_code:
        sku = get_sku_by_code(database, sku_code, active_only=True)
        if not sku:
            flash("COD nao cadastrado ou inativo. Entrada bloqueada.", "danger")
    return render_template(
        "movement_form.html",
        mode="entrada",
        sku=sku,
        sku_code=sku_code,
        backflush=backflush,
        po_prompt=po_prompt,
        entry_draft=entry_draft,
        idempotency_key=idempotency_key,
    )


@app.route("/bom/importar", methods=["GET", "POST"])
@login_required
@permission_required("estoque.import")
def import_bom():
    result = None
    if request.method == "POST":
        database = db()
        try:
            sku_result, result = sync_catalog_from_cadastro(database, include_bom=True, force=True)
        except Exception as exc:
            database.rollback()
            flash(f"Falha ao sincronizar B.O.M: {exc}", "danger")
            return redirect(url_for("import_bom"))
        if sku_result.get("errors"):
            flash_local_update_result("CODs", sku_result)
            return redirect(url_for("import_bom"))
        if result["errors"]:
            flash("Sincronizacao cancelada. Nenhuma estrutura B.O.M foi alterada.", "danger")
        else:
            flash(
                f"B.O.M sincronizada: {result['processed']} componente(s) em "
                f"{result['items']} item(ns). Estruturas antigas substituidas: {result['deleted']}.",
                "success",
            )
            return redirect(url_for("import_bom"))
    return render_template("bom_import.html", result=result, cadastro_status=cadastro_supabase_status())


@app.route("/bom/atualizar-local", methods=["POST"])
@login_required
@permission_required("estoque.import")
def atualizar_bom_local():
    database = db()
    sku_result, result = sync_catalog_from_cadastro(database, include_bom=True, force=True)
    if sku_result.get("errors"):
        flash_local_update_result("CODs", sku_result)
        return redirect(request.referrer or url_for("import_bom"))
    flash_local_update_result("B.O.M", result)
    return redirect(request.referrer or url_for("import_bom"))


@app.route("/saida", methods=["GET", "POST"])
@login_required
@permission_required("estoque.commitment.create")
def saida():
    database = db()
    sku = None
    sku_code = request.args.get("sku", "").strip()
    selected_work_order_ids = []
    # O template também é usado pela entrada e sempre espera um rascunho.
    # Inicializá-lo aqui impede que a tela de empenho falhe antes de registrar
    # qualquer movimentação e preserva os campos quando houver validação.
    entry_draft = {}
    idempotency_key = (
        str(request.form.get("idempotency_key") or "").strip()
        or f"stock-commitment:{uuid4()}"
    )
    if request.method == "POST":
        selected_work_order_ids = list(
            dict.fromkeys(
                str(value).strip()
                for value in request.form.getlist("work_order_id")
                if str(value).strip()
            )
        )
        try:
            sku = get_sku_by_code(database, request.form.get("sku"), active_only=True)
            if not sku:
                raise ValueError("COD nao cadastrado ou inativo. Empenho bloqueado.")
            movement_kwargs = {
                "documento": request.form.get("documento", ""),
                "observacao": request.form.get("observacao", ""),
                "setor": request.form.get("setor", ""),
                "reference_text": request.form.get("reference_text", ""),
                "link_updated_by": session["user_id"],
                "require_context": True,
            }
            if len(selected_work_order_ids) > 1:
                quantidade_total = to_decimal(request.form.get("quantidade"))
                register_commitment_for_work_orders(
                    database,
                    sku,
                    quantidade_total,
                    session["user_id"],
                    selected_work_order_ids,
                    idempotency_key=idempotency_key,
                    **movement_kwargs,
                )
                per_work_order = decimal_to_str(
                    quantidade_total / len(selected_work_order_ids)
                )
                flash(
                    f"Rateio confirmado: total {decimal_to_str(quantidade_total)} em "
                    f"{len(selected_work_order_ids)} O.S. ({per_work_order} por O.S.).",
                    "success",
                )
            else:
                register_movement(
                    database,
                    sku,
                    "EMPENHO",
                    request.form.get("quantidade"),
                    session["user_id"],
                    work_order_id=selected_work_order_ids[0]
                    if selected_work_order_ids
                    else None,
                    idempotency_key=idempotency_key,
                    **movement_kwargs,
                )
                flash("Empenho registrado com sucesso.", "success")
            return redirect(url_for("saida"))
        except Exception as exc:
            database.rollback()
            flash(str(exc), "danger")
            sku_code = request.form.get("sku", "")
            entry_draft = {
                "sku": sku_code,
                "quantidade": request.form.get("quantidade", ""),
                "documento": request.form.get("documento", ""),
                "observacao": request.form.get("observacao", ""),
                "work_order_ids": selected_work_order_ids,
                "setor": request.form.get("setor", ""),
                "reference_text": request.form.get("reference_text", ""),
            }
    if sku_code:
        sku = get_sku_by_code(database, sku_code, active_only=True)
        if not sku:
            flash("COD nao cadastrado ou inativo. Empenho bloqueado.", "danger")
    return render_template(
        "movement_form.html",
        mode="saida",
        sku=sku,
        sku_code=sku_code,
        idempotency_key=idempotency_key,
        entry_draft=entry_draft,
        selected_work_order_ids=selected_work_order_ids,
    )


@app.route("/empenhos/importar", methods=["GET", "POST"])
@login_required
@permission_required("estoque.commitment.create")
def import_commitments():
    database = db()
    result = None
    if request.method == "POST":
        try:
            if request.form.get("action") == "confirm_mass_materials":
                rows = mass_material_rows_from_form(request.form)
            else:
                file = request.files.get("file")
                if not file or not file.filename:
                    flash("Selecione uma planilha Excel para importar.", "danger")
                    return redirect(url_for("import_commitments"))
                preview = parse_mass_materials_from_excel(file)
                if preview["errors"]:
                    result = {"errors": preview["errors"]}
                    flash("A planilha possui erros. Nenhum empenho foi registrado.", "danger")
                    return render_template("commitment_import.html", result=result)
                if preview["missing_quantities"]:
                    return render_template(
                        "commitment_import.html",
                        result=None,
                        preview=preview,
                        documento=request.form.get("documento", ""),
                        observacao=request.form.get("observacao", ""),
                    )
                rows = preview["rows"]
            result = import_mass_material_movements(
                database,
                rows,
                "EMPENHO",
                session["user_id"],
                documento=request.form.get("documento", ""),
                observacao=request.form.get("observacao", ""),
            )
            if result["errors"]:
                flash("A planilha possui erros. Nenhum empenho foi registrado.", "danger")
            else:
                detail = (
                    f" Conjuntos ignorados: {result.get('skipped_assemblies', 0)}."
                    if result.get("skipped_assemblies")
                    else ""
                )
                flash(
                    f"Empenhos importados: {result['processed']} item(ns), total empenhado {result['total_committed']}.{detail}",
                    "success",
                )
                return redirect(url_for("import_commitments"))
        except Exception as exc:
            database.rollback()
            flash(f"Falha ao importar planilha: {exc}", "danger")
    return render_template("commitment_import.html", result=result)


@app.route("/baixa", methods=["GET", "POST"])
@login_required
@permission_required("estoque.consumption.create")
def baixa():
    database = db()
    user = current_user()
    result = None
    sku = None
    sku_code = request.args.get("sku", "").strip()
    idempotency_key = (
        str(request.form.get("idempotency_key") or "").strip()
        or f"stock-consumption:{uuid4()}"
    )
    if request.method == "POST":
        try:
            if request.form.get("action") == "confirm_mass_materials":
                rows = mass_material_rows_from_form(request.form)
            elif request.form.get("action") == "manual_baixa":
                sku = get_sku_by_code(database, request.form.get("sku"), active_only=True)
                if not sku:
                    raise ValueError("COD nao cadastrado ou inativo. Baixa bloqueada.")
                baixa_manual = register_movement(
                    database,
                    sku,
                    "BAIXA",
                    request.form.get("quantidade"),
                    session["user_id"],
                    documento=request.form.get("documento", ""),
                    observacao=request.form.get("observacao", ""),
                    allow_negative=can(user, "estoque.settings.manage") or get_setting_bool(database, "allow_negative_stock", False),
                    work_order_id=request.form.get("work_order_id"),
                    setor=request.form.get("setor", ""),
                    reference_text=request.form.get("reference_text", ""),
                    link_updated_by=session["user_id"],
                    require_context=True,
                    idempotency_key=idempotency_key,
                )
                flash(f"Baixa manual registrada: {decimal_to_str(baixa_manual.quantidade)} de {sku.sku}.", "success")
                return redirect(url_for("baixa", sku=sku.sku))
            else:
                file = request.files.get("file")
                if not file or not file.filename:
                    flash("Selecione uma planilha Excel para importar.", "danger")
                    return redirect(url_for("baixa"))
                pending_preview = parse_pending_commitment_consumptions_from_excel(file)
                if pending_preview is not None:
                    if not can(user, "estoque.commitment.reconcile_admin"):
                        flash(
                            "Somente ADMIN pode baixar pela coluna ID_EMPENHO. "
                            "A baixa manual normal continua disponivel.",
                            "danger",
                        )
                        return redirect(url_for("baixa"))
                    if pending_preview["errors"]:
                        result = {"errors": pending_preview["errors"]}
                        flash("A planilha possui erros. Nenhuma baixa foi registrada.", "danger")
                        return render_template("consumption_import.html", result=result)
                    result = import_pending_commitment_consumptions(
                        database,
                        pending_preview["rows"],
                        session["user_id"],
                        documento=request.form.get("documento", ""),
                        observacao=request.form.get("observacao", ""),
                        allow_negative=can(user, "estoque.settings.manage")
                        or get_setting_bool(database, "allow_negative_stock", False),
                    )
                    if result["errors"]:
                        flash("A planilha possui erros. Nenhuma baixa foi registrada.", "danger")
                    else:
                        flash(
                            f"Baixa de empenhos importada: {result['processed']} item(ns), "
                            f"total baixado {result['total_consumed']}.",
                            "success",
                        )
                        return redirect(url_for("baixa"))
                    return render_template("consumption_import.html", result=result)
                file.stream.seek(0)
                preview = parse_mass_materials_from_excel(file)
                if preview["errors"]:
                    result = {"errors": preview["errors"]}
                    flash("A planilha possui erros. Nenhuma baixa foi registrada.", "danger")
                    return render_template("consumption_import.html", result=result)
                preview = skip_preparation_rows_for_consumption(preview)
                if preview["missing_quantities"]:
                    return render_template(
                        "consumption_import.html",
                        result=None,
                        preview=preview,
                        documento=request.form.get("documento", ""),
                        observacao=request.form.get("observacao", ""),
                    )
                rows = preview["rows"]
            result = import_mass_material_movements(
                database,
                rows,
                "BAIXA",
                session["user_id"],
                documento=request.form.get("documento", ""),
                observacao=request.form.get("observacao", ""),
                allow_negative=can(user, "estoque.settings.manage") or get_setting_bool(database, "allow_negative_stock", False),
            )
            if result["errors"]:
                flash("A planilha possui erros. Nenhuma baixa foi registrada.", "danger")
            else:
                detail = (
                    f" Conjuntos ignorados: {result.get('skipped_assemblies', 0)}."
                    if result.get("skipped_assemblies")
                    else ""
                )
                if result.get("skipped_preparation"):
                    detail = f"{detail} Preparacao ignorada: {result.get('skipped_preparation')} linha(s)."
                flash(
                    f"Baixa importada: {result['processed']} item(ns), total consumido {result['total_consumed']}.{detail}",
                    "success",
                )
                return redirect(url_for("baixa"))
        except Exception as exc:
            database.rollback()
            flash(f"Falha ao registrar baixa: {exc}", "danger")
            sku_code = request.form.get("sku", sku_code)
    if sku_code:
        sku = get_sku_by_code(database, sku_code, active_only=True)
        if not sku:
            flash("COD nao cadastrado ou inativo. Baixa bloqueada.", "danger")
    return render_template(
        "consumption_import.html",
        result=result,
        sku=sku,
        sku_code=sku_code,
        idempotency_key=idempotency_key,
    )


@app.route("/empenhos/corrigir", methods=["GET", "POST"])
@login_required
@roles_required("ADMIN")
@permission_required("estoque.commitment.reconcile_admin")
def correct_commitments():
    database = db()
    preview = None
    payload_json = ""
    if request.method == "POST":
        try:
            action = request.form.get("action", "preview")
            if action == "apply":
                rows = json.loads(request.form.get("payload_json") or "[]")
                if not rows:
                    raise ValueError("A previa expirou ou nao possui alteracoes.")
                result = apply_commitment_corrections(
                    database,
                    rows,
                    session["user_id"],
                    global_reason=request.form.get("global_reason", ""),
                )
                flash(
                    "Correcao concluida: "
                    f"{result['processed']} empenho(s), "
                    f"{result['linked']} vinculo(s) de O.S. e "
                    f"{result['canceled']} cancelamento(s). Nenhum saldo fisico foi alterado.",
                    "success",
                )
                return redirect(url_for("correct_commitments"))

            file = request.files.get("file")
            if not file or not file.filename:
                raise ValueError("Selecione a planilha exportada de empenhos pendentes.")
            parsed = parse_commitment_corrections_from_excel(file)
            if parsed["errors"]:
                preview = {
                    "operations": [],
                    "errors": parsed["errors"],
                    "changed": 0,
                    "unchanged": 0,
                    "ignored": 0,
                    "total_rows": len(parsed["rows"]),
                }
            else:
                preview = preview_commitment_corrections(database, parsed["rows"])
                changed_rows = [
                    operation["row"]
                    for operation in preview["operations"]
                    if operation["changes"] and not operation["errors"]
                ]
                payload_json = json.dumps(changed_rows, ensure_ascii=False, default=str)
        except Exception as exc:
            database.rollback()
            flash(f"Falha ao revisar empenhos: {exc}", "danger")
    return render_template(
        "commitment_correction.html",
        preview=preview,
        payload_json=payload_json,
    )


@app.route("/inventario-mobile")
@login_required
def inventory_mobile_legacy():
    return redirect(url_for("inventory_mobile"))


@app.route("/inventario", methods=["GET", "POST"])
@login_required
@permission_required("estoque.inventory.manage")
def inventory_mobile():
    database = db()
    user = current_user()
    sku = None
    sku_code = request.args.get("sku", "").strip()

    if request.method == "POST":
        try:
            sku = get_sku_by_code(database, request.form.get("sku"), active_only=True)
            if not sku:
                raise ValueError("COD nao cadastrado ou inativo.")
            counted_qty = request.form.get("quantidade_contada")
            movement = adjust_balance_to_count(
                database,
                sku,
                counted_qty,
                user.id,
                documento="INVENTARIO",
                observacao=request.form.get("observacao", ""),
            )
            diferenca = to_decimal(movement.saldo_posterior) - to_decimal(movement.saldo_anterior)
            flash(
                f"Inventario salvo: {sku.sku}. Diferenca {decimal_to_str(diferenca)}.",
                "success" if diferenca == 0 else "warning",
            )
            return redirect(url_for("inventory_mobile"))
        except Exception as exc:
            database.rollback()
            flash(str(exc), "danger")
            sku_code = request.form.get("sku", "")

    if sku_code:
        sku = get_sku_by_code(database, sku_code, active_only=True)
        if not sku:
            flash("COD nao cadastrado ou inativo.", "danger")

    last_counts = (
        database.query(Movement)
        .filter(Movement.tipo == "INVENTARIO", Movement.usuario_id == user.id)
        .order_by(Movement.created_at.desc())
        .limit(12)
        .all()
    )

    return render_template(
        "inventory_mobile.html",
        sku=sku,
        sku_code=sku_code,
        last_counts=last_counts,
    )


@app.route("/imprimir-etiqueta", methods=["GET", "POST"])
@login_required
@permission_required("estoque.labels.use")
def print_label():
    database = db()
    user = current_user()
    sku = None
    sku_code = request.values.get("sku", "").strip()
    if sku_code:
        sku = get_sku_by_code(database, sku_code)
        if not sku:
            flash("COD nao cadastrado.", "danger")
        elif not can_print_sku(database, sku, user):
            flash("COD inativo. Impressao bloqueada.", "danger")
            sku = None

    if request.method == "POST" and sku:
        try:
            quantidade = int(request.form.get("quantidade") or 1)
            if quantidade <= 0:
                raise ValueError("Quantidade de etiquetas deve ser maior que zero.")
            job = create_label_job(database, sku, quantidade, "MANUAL", user.id)
            zpl = zpl_for_quantity(sku.sku, sku.descricao, quantidade)
            path = save_zpl_file(zpl, prefix=f"etiqueta_{sku.sku}")
            job.zpl_path = str(path)
            database.commit()
            action = request.form.get("action")
            if action == "print":
                if request_print_mode() != "server":
                    job.status = "ERRO"
                    job.erro = direct_print_unavailable_message()
                    database.commit()
                    flash(direct_print_unavailable_message(), "warning")
                    return send_file(path, as_attachment=True)
                print_label_job(database, job, printer_name=configured_printer_name(database))
                flash(f"{quantidade} etiqueta(s) enviada(s) para impressao.", "success")
            else:
                return send_file(path, as_attachment=True)
            return redirect(url_for("print_label"))
        except Exception as exc:
            database.rollback()
            flash(str(exc), "danger")
    return render_template("print_label.html", sku=sku, sku_code=sku_code)


@app.route("/api/labels/zpl", methods=["POST"])
@login_required
@permission_required("estoque.labels.use")
def api_label_zpl():
    database = db()
    user = current_user()
    payload = request.get_json(silent=True) or request.form
    sku = get_sku_by_code(database, payload.get("sku"))
    if not sku:
        return jsonify({"ok": False, "error": "COD nao cadastrado."}), 404
    if not can_print_sku(database, sku, user):
        return jsonify({"ok": False, "error": "COD inativo. Impressao bloqueada."}), 400
    try:
        quantidade = int(payload.get("quantidade") or 1)
        if quantidade <= 0:
            raise ValueError("Quantidade de etiquetas deve ser maior que zero.")
        job = create_label_job(database, sku, quantidade, "MANUAL", user.id)
        zpl = zpl_for_quantity(sku.sku, sku.descricao, quantidade)
        path = save_zpl_file(zpl, prefix=f"etiqueta_{sku.sku}")
        job.zpl_path = str(path)
        database.commit()
        return jsonify({"ok": True, "job_id": job.id, "zpl": zpl, "path": str(path)})
    except Exception as exc:
        database.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


def movement_filter_redirect_args(source, default_type=""):
    values = {
        "tipo": str(source.get("tipo", default_type) or default_type).strip(),
        "movement_id": str(source.get("movement_id", "") or "").strip(),
        "sku": str(source.get("sku", "") or "").strip(),
        "vinculo": str(source.get("vinculo", "") or "").strip(),
        "status": str(source.get("status", "") or "").strip(),
    }
    return {key: value for key, value in values.items() if value}


@app.route("/movimentacoes")
@login_required
@permission_required("estoque.movement.view")
def movements():
    database = db()
    user = current_user()
    tipo = str(request.args.get("tipo", "") or "").strip().upper()
    movement_id_filter = str(request.args.get("movement_id", "") or "").strip()
    sku_filter = str(request.args.get("sku", "") or "").strip()
    link_filter = str(request.args.get("vinculo", "") or "").strip()
    status_filter = str(request.args.get("status", "") or "").strip().upper()
    movement_filters = {
        "tipo": tipo,
        "movement_id": movement_id_filter,
        "sku": sku_filter,
        "vinculo": link_filter,
        "status": status_filter,
    }
    query = database.query(Movement)
    if not can(user, "estoque.movement.cancel_any"):
        query = query.filter(Movement.tipo.in_(["ENTRADA", "EMPENHO", "BAIXA", "SAIDA"]))
    if tipo:
        if tipo == "EMPENHO":
            query = query.filter(Movement.tipo.in_(["EMPENHO", "SAIDA"]))
        else:
            query = query.filter(Movement.tipo == tipo)

    if movement_id_filter:
        movement_ids = {
            int(value)
            for value in re.findall(r"\d+", movement_id_filter)
        }
        query = query.filter(
            Movement.id.in_(movement_ids) if movement_ids else Movement.id == -1
        )

    if sku_filter:
        normalized_sku = sku_filter.upper()
        query = query.join(Movement.sku).filter(
            or_(
                func.upper(SKU.sku).contains(normalized_sku, autoescape=True),
                func.upper(SKU.descricao).contains(normalized_sku, autoescape=True),
            )
        )

    if status_filter:
        if status_filter == "ATIVA":
            query = query.filter(
                or_(Movement.movement_status == "ATIVA", Movement.movement_status.is_(None))
            )
        else:
            query = query.filter(Movement.movement_status == status_filter)

    if link_filter:
        normalized_link = link_filter.upper()
        work_order_ids = [
            str(value)
            for value in database.execute(
                text(
                    """
                    select w.id
                      from erp_work_orders w
                      join erp_vehicle_entries e on e.id=w.vehicle_entry_id
                      join erp_vehicles v on v.id=e.vehicle_id
                     where upper(coalesce(w.numero_os,'')) like :pattern
                        or upper(cast(e.item_number as text)) like :pattern
                        or upper(coalesce(v.chassi,'')) like :pattern
                    """
                ),
                {"pattern": f"%{normalized_link}%"},
            ).scalars()
        ]
        link_clauses = [
            func.upper(func.coalesce(Movement.setor, "")).contains(
                normalized_link,
                autoescape=True,
            ),
            func.upper(func.coalesce(Movement.reference_text, "")).contains(
                normalized_link,
                autoescape=True,
            ),
            func.upper(func.coalesce(Movement.documento, "")).contains(
                normalized_link,
                autoescape=True,
            ),
        ]
        if work_order_ids:
            link_clauses.append(Movement.work_order_id.in_(work_order_ids))
        query = query.filter(or_(*link_clauses))

    result_count = query.order_by(None).count()
    rows = query.order_by(Movement.created_at.desc()).limit(500).all()
    operation_ids = {
        str(movement.operation_id)
        for movement in rows
        if movement.operation_id
        and movement.source_type != "MOVEMENT_CANCELLATION"
    }
    operation_sizes = {}
    if operation_ids:
        operation_sizes = {
            str(operation_id): count
            for operation_id, count in (
                database.query(Movement.operation_id, func.count(Movement.id))
                .filter(
                    Movement.operation_id.in_(operation_ids),
                    Movement.source_type != "MOVEMENT_CANCELLATION",
                )
                .group_by(Movement.operation_id)
                .all()
            )
        }
    available_snapshots = movement_available_snapshots(database, rows)
    work_order_cache = {}
    for movement in rows:
        movement.pending_commitment = pending_commitment_for_movement(database, movement)
        movement.consumption_idempotency_key = (
            f"commitment-consumption:{movement.id}:{uuid4()}"
        )
        movement.operation_size = operation_sizes.get(
            str(movement.operation_id),
            0,
        )
        movement.saldo_posterior_disponivel = available_snapshots.get(movement.id, to_decimal(movement.saldo_posterior))
        movement.work_order_label = ""
        if movement.work_order_id:
            key = str(movement.work_order_id)
            if key not in work_order_cache:
                try:
                    context = resolve_movement_context(
                        database,
                        work_order_id=key,
                        active_work_order_only=False,
                    )
                    work_order_cache[key] = context["work_order"] or {}
                except ValueError:
                    work_order_cache[key] = {}
            summary = work_order_cache[key]
            if summary:
                movement.work_order_label = (
                    f"O.S. {summary.get('numero_os') or summary.get('item_number')} "
                    f"· {str(summary.get('chassi') or '')[-8:]}"
                )
    return render_template(
        "movements.html",
        movements=rows,
        tipo=tipo,
        movement_filters=movement_filters,
        result_count=result_count,
        can_export=user_can_export(database, user),
        can_cancel_any=can(user, "estoque.movement.cancel_any"),
        can_cancel_own=can(user, "estoque.movement.cancel_own"),
    )


@app.route("/movimentacoes/<int:movement_id>/baixar-empenho", methods=["POST"])
@login_required
@roles_required("ADMIN")
@permission_required("estoque.commitment.reconcile_admin")
def consume_commitment_route(movement_id):
    database = db()
    user = current_user()
    movement = database.get(Movement, movement_id)
    try:
        baixa = register_consumption_from_commitment(
            database,
            movement,
            request.form.get("quantidade", ""),
            session["user_id"],
            documento=request.form.get("documento", ""),
            observacao=request.form.get("observacao", ""),
            allow_negative=can(user, "estoque.settings.manage") or get_setting_bool(database, "allow_negative_stock", False),
            work_order_id=request.form.get("work_order_id"),
            setor=request.form.get("setor", ""),
            reference_text=request.form.get("reference_text", ""),
            correct_context=request.form.get("correct_context") == "1",
            context_reason=request.form.get("context_reason", ""),
            idempotency_key=request.form.get("idempotency_key"),
        )
        flash(
            f"Baixa {baixa.id} gerada a partir do empenho {movement_id}: {decimal_to_str(baixa.quantidade)}.",
            "success",
        )
    except Exception as exc:
        database.rollback()
        flash(f"Falha ao baixar empenho: {exc}", "danger")
    return redirect(url_for("movements", **movement_filter_redirect_args(request.form, "EMPENHO")))


@app.route("/movimentacoes/<int:movement_id>/cancelar", methods=["POST"])
@login_required
@permission_required("estoque.movement.view")
def cancel_movement_route(movement_id):
    database = db()
    user = current_user()
    allow_any = can(user, "estoque.movement.cancel_any")
    if not allow_any and not can(user, "estoque.movement.cancel_own"):
        flash("Seu perfil nao pode cancelar movimentacoes.", "danger")
        return redirect(url_for("movements", **movement_filter_redirect_args(request.form)))
    movement = database.get(Movement, movement_id)
    try:
        canceled, reversal, replayed = cancel_movement(
            database,
            movement,
            user.id,
            request.form.get("reason", ""),
            allow_any=allow_any,
            allow_negative=get_setting_bool(database, "allow_negative_stock", False),
        )
        if replayed:
            if canceled.operation_id:
                flash(
                    f"Operacao composta do movimento {movement_id} ja estava "
                    f"cancelada ({getattr(canceled, 'canceled_operation_size', 0)} "
                    "movimentos).",
                    "warning",
                )
            else:
                flash(f"Movimentacao {movement_id} ja estava cancelada.", "warning")
        elif reversal:
            if canceled.operation_id:
                flash(
                    f"Operacao composta cancelada integralmente: "
                    f"{getattr(canceled, 'canceled_operation_size', 0)} movimentos "
                    "e seus ajustes compensatorios foram registrados.",
                    "success",
                )
            else:
                flash(
                    f"Movimentacao {movement_id} cancelada; ajuste compensatorio "
                    f"{reversal.id} registrado.",
                    "success",
                )
        else:
            flash(f"Movimentacao {movement_id} cancelada.", "success")
    except Exception as exc:
        database.rollback()
        flash(f"Falha ao cancelar movimentacao: {exc}", "danger")
    return redirect(url_for("movements", **movement_filter_redirect_args(request.form)))


@app.route("/movimentacoes/<int:movement_id>/excluir", methods=["POST"])
@login_required
@roles_required("ADM")
def delete_movement_route(movement_id):
    if shared_rbac_enabled():
        flash(
            "Exclusao fisica desativada. Use Cancelar para preservar o historico "
            "e gerar o ajuste compensatorio.",
            "warning",
        )
        return redirect(url_for("movements", tipo=request.form.get("tipo", "")))
    database = db()
    movement = database.get(Movement, movement_id)
    try:
        sku_code = movement.sku.sku if movement else ""
        saldo_corrigido = delete_movement(
            database,
            movement,
            allow_negative=get_setting_bool(database, "allow_negative_stock", False),
        )
        flash(
            f"Movimentacao {movement_id} excluida. Saldo atual de {sku_code}: {decimal_to_str(saldo_corrigido)}.",
            "success",
        )
    except Exception as exc:
        database.rollback()
        flash(f"Falha ao excluir movimentacao: {exc}", "danger")
    return redirect(url_for("movements", tipo=request.form.get("tipo", "")))


@app.route("/relatorios")
@login_required
@permission_required("estoque.reports.view")
def reports():
    database = db()
    return render_template("reports.html", can_export=user_can_export(database, current_user()))


@app.route("/relatorios/exportar/<tipo>")
@login_required
@permission_required("estoque.reports.view")
def export_report(tipo):
    database = db()
    user = current_user()
    if not user_can_export(database, user):
        flash("Exportacao nao permitida para seu perfil.", "danger")
        return redirect(url_for("reports"))
    if tipo == "estoque":
        path = export_stock_report(database, user, {})
    elif tipo == "entradas":
        path = export_movements_report(database, user, "ENTRADA")
    elif tipo in {"empenhos", "saidas"}:
        path = export_movements_report(database, user, ["EMPENHO", "SAIDA"])
    elif tipo == "empenhos_pendentes":
        path = export_pending_commitments_report(database, user)
    elif tipo == "baixas":
        path = export_movements_report(database, user, "BAIXA")
    elif tipo == "movimentacoes":
        path = export_movements_report(database, user)
    elif tipo == "inventario":
        path = export_inventory_report(database, user)
    else:
        flash("Relatorio invalido.", "danger")
        return redirect(url_for("reports"))
    return send_file(path, as_attachment=True)


@app.route("/backup", methods=["POST"])
@login_required
@permission_required("estoque.settings.manage")
def backup():
    path = create_backup()
    flash(f"Backup gerado: {path}", "success")
    return redirect(url_for("settings"))


@app.route("/resetar-dados", methods=["POST"])
@login_required
@permission_required("estoque.settings.manage")
def reset_data():
    database = db()
    try:
        deleted = reset_operational_data(database)
        flash(
            "Dados operacionais resetados: "
            f"{deleted['movements']} movimentacoes, "
            f"{deleted['inventory_counts']} contagens, "
            f"{deleted['inventory_sessions']} sessoes e "
            f"{deleted['label_print_jobs']} jobs de etiqueta.",
            "success",
        )
    except Exception as exc:
        database.rollback()
        flash(f"Falha ao resetar dados: {exc}", "danger")
    return redirect(url_for("settings"))


@app.route("/inventario-etiquetas", methods=["GET", "POST"])
@login_required
@permission_required("estoque.inventory.manage")
def inventory_labels():
    database = db()
    user = current_user()
    if request.method == "POST":
        action = request.form.get("action")
        try:
            active_session = get_active_inventory_session(database)
            if action == "open_session":
                session_obj, created = open_inventory_session(database, user.id, request.form.get("observacao", ""))
                flash("Sessao de inventario aberta." if created else f"Sessao {session_obj.id} ja estava aberta.", "success")

            elif action == "add_job":
                sku = get_sku_by_code(database, request.form.get("sku"))
                if not sku:
                    raise ValueError("COD nao cadastrado.")
                if not can_print_sku(database, sku, user):
                    raise ValueError("COD inativo. Impressao bloqueada.")
                create_label_job(
                    database,
                    sku,
                    int(request.form.get("quantidade") or 1),
                    "INVENTARIO" if active_session else "MANUAL",
                    user.id,
                    active_session.id if active_session else None,
                )
                flash("Etiqueta adicionada a fila.", "success")

            elif action == "selected_jobs":
                created = 0
                for sku_id in request.form.getlist("selected_skus"):
                    sku = database.get(SKU, int(sku_id))
                    qty = int(request.form.get(f"qty_{sku_id}") or 1)
                    if sku and can_print_sku(database, sku, user):
                        create_label_job(
                            database,
                            sku,
                            qty,
                            "LOTE",
                            user.id,
                            active_session.id if active_session else None,
                        )
                        created += 1
                flash(f"{created} COD(s) adicionados a fila.", "success")

            elif action in {"generate_active", "generate_positive"}:
                qty = int(request.form.get("quantidade_lote") or 1)
                query = database.query(SKU).filter(SKU.active.is_(True))
                if action == "generate_positive":
                    query = query.join(StockBalance).filter(StockBalance.saldo_atual > 0)
                created = 0
                for sku in query.order_by(SKU.sku).all():
                    create_label_job(
                        database,
                        sku,
                        qty,
                        "LOTE" if action == "generate_active" else "INVENTARIO",
                        user.id,
                        active_session.id if active_session else None,
                    )
                    created += 1
                flash(f"{created} etiquetas adicionadas a fila.", "success")

            elif action == "import_jobs":
                file = request.files.get("file")
                if not file or not file.filename.lower().endswith(".xlsx"):
                    raise ValueError("Envie uma planilha .xlsx com COD e QUANTIDADE.")
                result = import_label_jobs_from_excel(database, file, user.id, active_session.id if active_session else None)
                flash(f"Importacao da fila concluida: {result['created']} registros criados.", "success")
                for error in result["errors"][:10]:
                    flash(error, "warning")

            elif action == "import_counts":
                if not active_session:
                    raise ValueError("Abra uma sessao de inventario antes de importar contagens.")
                file = request.files.get("file")
                if not file or not file.filename.lower().endswith((".xlsx", ".xlsm", ".xltx", ".xltm")):
                    raise ValueError("Envie uma planilha Excel valida com COD e SALDO_CONTADO.")
                result = import_inventory_counts_from_excel(database, file, active_session.id, user.id)
                if result["errors"]:
                    raise ValueError("Importacao cancelada. " + " | ".join(result["errors"][:5]))
                flash(f"Contagem em massa importada: {result['processed']} COD(s) contados.", "success")

            elif action == "import_count_additions":
                if not active_session:
                    raise ValueError("Abra uma sessao de inventario antes de somar saldos.")
                file = request.files.get("file")
                if not file or not file.filename.lower().endswith((".xlsx", ".xlsm", ".xltx", ".xltm")):
                    raise ValueError("Envie uma planilha Excel valida com COD e SALDO_SOMAR.")
                result = import_inventory_balance_additions_from_excel(database, file, active_session.id, user.id)
                if result["errors"]:
                    raise ValueError("Importacao cancelada. " + " | ".join(result["errors"][:5]))
                flash(
                    f"Saldos somados na contagem: {result['processed']} COD(s), "
                    f"total adicionado {result['total_added']}.",
                    "success",
                )

            elif action == "save_all_zpl":
                jobs = (
                    database.query(LabelPrintJob)
                    .filter(LabelPrintJob.status.in_(["PENDENTE", "ERRO"]))
                    .order_by(LabelPrintJob.created_at)
                    .all()
                )
                chunks = []
                for job in jobs:
                    path = prepare_label_job_file(database, job)
                    chunks.append(Path(path).read_text(encoding="utf-8"))
                combined = "\n".join(chunks)
                saved = save_zpl_file(combined, prefix="fila_etiquetas")
                return send_file(saved, as_attachment=True)

            elif action == "count_sku":
                if not active_session:
                    raise ValueError("Abra uma sessao de inventario antes de contar.")
                sku = get_sku_by_code(database, request.form.get("count_sku"), active_only=True)
                if not sku:
                    raise ValueError("COD nao cadastrado ou inativo.")
                count = save_inventory_count(database, active_session.id, sku, request.form.get("quantidade_contada"), user.id)
                flash(
                    f"Contagem salva: {sku.sku}. Diferenca {decimal_to_str(count.diferenca)}.",
                    "success" if count.diferenca == 0 else "warning",
                )

            elif action == "finalize_inventory":
                if not active_session:
                    raise ValueError("Nao ha sessao aberta.")
                adjusted = close_inventory_and_adjust(database, active_session, user.id)
                flash(f"Inventario finalizado. {adjusted} ajuste(s) gerados.", "success")

            elif action == "cancel_pending":
                query = database.query(LabelPrintJob).filter(LabelPrintJob.status == "PENDENTE")
                updated = query.update({LabelPrintJob.status: "CANCELADO"}, synchronize_session=False)
                database.commit()
                flash(f"{updated} job(s) cancelados.", "success")

        except Exception as exc:
            database.rollback()
            flash(str(exc), "danger")
        return redirect(url_for("inventory_labels"))

    active_session = get_active_inventory_session(database)
    stats = inventory_stats(database, active_session)
    jobs_query = database.query(LabelPrintJob).order_by(LabelPrintJob.created_at.desc())
    jobs = jobs_query.limit(200).all()
    counts = []
    if active_session:
        counts = (
            database.query(InventoryCount)
            .filter_by(session_id=active_session.id)
            .order_by(InventoryCount.counted_at.desc())
            .limit(20)
            .all()
        )
    skus_for_selection = database.query(SKU).filter(SKU.active.is_(True)).order_by(SKU.sku).limit(300).all()
    return render_template(
        "inventory_labels.html",
        active_session=active_session,
        stats=stats,
        jobs=jobs,
        counts=counts,
        queue_summary=label_queue_summary(database),
        skus_for_selection=skus_for_selection,
    )


@app.route("/inventario/exportar-previa")
@login_required
@permission_required("estoque.inventory.manage")
def export_inventory_preview_route():
    database = db()
    active_session = get_active_inventory_session(database)
    if not active_session:
        flash("Nao ha sessao de inventario aberta.", "danger")
        return redirect(url_for("inventory_labels"))
    path = export_inventory_preview(database, current_user(), active_session)
    return send_file(path, as_attachment=True)


@app.route("/api/local-print-status", methods=["GET", "OPTIONS"])
def api_local_print_status():
    if request.method == "OPTIONS":
        return add_bridge_cors_headers(jsonify({"ok": True}))
    if not bridge_origin_allowed(request.headers.get("Origin", "")):
        return jsonify({"ok": False, "error": "Origem nao autorizada para a ponte local."}), 403
    response = jsonify({"ok": direct_print_available() and is_loopback_request(), "windows": direct_print_available()})
    return add_bridge_cors_headers(response)


@app.route("/api/local-print-zpl", methods=["POST", "OPTIONS"])
def api_local_print_zpl():
    if request.method == "OPTIONS":
        return add_bridge_cors_headers(jsonify({"ok": True}))
    if not is_loopback_request():
        response = jsonify({"ok": False, "error": "Ponte local aceita apenas chamadas do proprio computador."})
        return add_bridge_cors_headers(response), 403
    if not bridge_origin_allowed(request.headers.get("Origin", "")):
        response = jsonify({"ok": False, "error": "Origem nao autorizada para a ponte local."})
        return add_bridge_cors_headers(response), 403
    if not direct_print_available():
        response = jsonify({"ok": False, "error": "Esta ponte local precisa rodar no Windows conectado a Zebra."})
        return add_bridge_cors_headers(response), 400

    payload = request.get_json(silent=True) or {}
    zpl = payload.get("zpl")
    if not zpl:
        response = jsonify({"ok": False, "error": "ZPL nao informado."})
        return add_bridge_cors_headers(response), 400

    database = db()
    try:
        printer_name = (payload.get("printer_name") or "").strip() or configured_printer_name(database)
        target_printer = print_zpl(zpl, printer_name=printer_name)
        response = jsonify({"ok": True, "printer": target_printer})
        return add_bridge_cors_headers(response)
    except Exception as exc:
        response = jsonify({"ok": False, "error": str(exc)})
        return add_bridge_cors_headers(response), 500


@app.route("/api/label-jobs/<int:job_id>/zpl", methods=["POST"])
@login_required
@permission_required("estoque.labels.use")
def api_label_job_zpl(job_id):
    database = db()
    user = current_user()
    job = database.get(LabelPrintJob, job_id)
    if not job:
        return jsonify({"ok": False, "error": "Job nao encontrado."}), 404
    if not can_access_label_job(job, user):
        return jsonify({"ok": False, "error": "Acesso restrito para este job."}), 403
    if not can_print_sku(database, job.sku, user):
        return jsonify({"ok": False, "error": "COD inativo. Impressao bloqueada."}), 400
    path = prepare_label_job_file(database, job)
    zpl = Path(path).read_text(encoding="utf-8")
    return jsonify({"ok": True, "job_id": job.id, "zpl": zpl, "path": str(path)})


@app.route("/api/label-jobs/<int:job_id>/local-result", methods=["POST"])
@login_required
@permission_required("estoque.labels.use")
def api_label_job_local_result(job_id):
    database = db()
    user = current_user()
    job = database.get(LabelPrintJob, job_id)
    if not job:
        return jsonify({"ok": False, "error": "Job nao encontrado."}), 404
    if not can_access_label_job(job, user):
        return jsonify({"ok": False, "error": "Acesso restrito para este job."}), 403

    payload = request.get_json(silent=True) or {}
    if payload.get("ok"):
        job.status = "IMPRESSO"
        job.erro = None
        job.printed_at = now_utc()
    elif payload.get("queue_local"):
        job.status = "PENDENTE"
        job.erro = payload.get("error") or local_bridge_unavailable_message()
    else:
        job.status = "ERRO"
        job.erro = payload.get("error") or local_bridge_unavailable_message()
    database.commit()
    return jsonify({"ok": True, "status": job.status, "printed_at": format_sao_paulo(job.printed_at, "%d/%m/%Y %H:%M:%S")})


@app.route("/api/label-jobs/<int:job_id>/print", methods=["POST"])
@login_required
@permission_required("estoque.labels.use")
def api_print_label_job(job_id):
    database = db()
    job = database.get(LabelPrintJob, job_id)
    if not job:
        return jsonify({"ok": False, "error": "Job nao encontrado."}), 404
    if not can_access_label_job(job, current_user()):
        return jsonify({"ok": False, "error": "Acesso restrito para este job."}), 403
    if not can_print_sku(database, job.sku, current_user()):
        return jsonify({"ok": False, "error": "COD inativo. Impressao bloqueada."}), 400
    if request_print_mode() != "server":
        job.status = "ERRO"
        job.erro = direct_print_unavailable_message()
        database.commit()
        return jsonify({"ok": False, "status": "ERRO", "error": direct_print_unavailable_message()}), 400
    try:
        print_label_job(database, job, printer_name=configured_printer_name(database))
        return jsonify({"ok": True, "status": job.status, "printed_at": format_sao_paulo(job.printed_at, "%d/%m/%Y %H:%M:%S")})
    except Exception as exc:
        return jsonify({"ok": False, "status": "ERRO", "error": str(exc)}), 500


@app.route("/api/label-jobs/<int:job_id>/save-zpl", methods=["POST"])
@login_required
@permission_required("estoque.labels.use")
def api_save_label_job(job_id):
    database = db()
    job = database.get(LabelPrintJob, job_id)
    if not job:
        return jsonify({"ok": False, "error": "Job nao encontrado."}), 404
    if not can_access_label_job(job, current_user()):
        return jsonify({"ok": False, "error": "Acesso restrito para este job."}), 403
    path = prepare_label_job_file(database, job)
    return jsonify({"ok": True, "path": str(path), "download_url": url_for("download_label_job_zpl", job_id=job.id)})


@app.route("/api/label-jobs/<int:job_id>/download-zpl")
@login_required
@permission_required("estoque.labels.use")
def download_label_job_zpl(job_id):
    database = db()
    job = database.get(LabelPrintJob, job_id)
    if not job:
        flash("Job nao encontrado.", "danger")
        return redirect(url_for("inventory_labels"))
    if not can_access_label_job(job, current_user()):
        flash("Acesso restrito para este job.", "danger")
        return redirect(url_for("print_label"))
    path = prepare_label_job_file(database, job)
    return send_file(path, as_attachment=True)


@app.route("/api/label-jobs/<int:job_id>/mark-printed", methods=["POST"])
@login_required
@permission_required("estoque.labels.use")
def api_mark_printed(job_id):
    database = db()
    job = database.get(LabelPrintJob, job_id)
    if not job:
        return jsonify({"ok": False, "error": "Job nao encontrado."}), 404
    if not can_access_label_job(job, current_user()):
        return jsonify({"ok": False, "error": "Acesso restrito para este job."}), 403
    job.status = "IMPRESSO"
    job.erro = None
    job.printed_at = now_utc()
    database.commit()
    return jsonify({"ok": True, "status": job.status})


@app.route("/api/label-jobs/<int:job_id>/cancel", methods=["POST"])
@login_required
@permission_required("estoque.labels.use")
def api_cancel_job(job_id):
    database = db()
    job = database.get(LabelPrintJob, job_id)
    if not job:
        return jsonify({"ok": False, "error": "Job nao encontrado."}), 404
    if not can_access_label_job(job, current_user()):
        return jsonify({"ok": False, "error": "Acesso restrito para este job."}), 403
    job.status = "CANCELADO"
    database.commit()
    return jsonify({"ok": True, "status": job.status})


@app.route("/templates/download/<name>")
@login_required
def download_template(name):
    allowed = {
        "skus": "template_importacao_skus.xlsx",
        "exemplo": "dados_exemplo.xlsx",
        "etiquetas": "template_etiquetas_lote.xlsx",
        "baixa": "template_baixa_consumo.xlsx",
        "empenhos": "template_empenhos.xlsx",
        "bom": "template_bom.xlsx",
        "contagem_inventario": "template_contagem_inventario.xlsx",
        "somar_saldo_inventario": "template_somar_saldo_inventario.xlsx",
    }
    if name not in allowed:
        flash("Template invalido.", "danger")
        return redirect(url_for("dashboard"))
    required_permission = {
        "skus": "estoque.skus.manage",
        "exemplo": "estoque.skus.manage",
        "etiquetas": "estoque.labels.use",
        "baixa": "estoque.consumption.create",
        "empenhos": "estoque.commitment.create",
        "bom": "estoque.import",
        "contagem_inventario": "estoque.inventory.manage",
        "somar_saldo_inventario": "estoque.inventory.manage",
    }[name]
    if not can(current_user(), required_permission):
        flash("Acesso restrito para este template.", "danger")
        return redirect(url_for("dashboard"))
    path = BASE_DIR / allowed[name]
    if not path.exists():
        create_template_files(BASE_DIR)
    return send_file(path, as_attachment=True)


# Backend contract used by Suprimentos and by the receipt screen.  These routes
# are deliberately server-side only; the browser never creates a stock movement.
@app.route("/api/erp/purchase-orders", methods=["POST"])
@login_required
@permission_required("suprimentos.purchase.create")
@erp_feature_required
def erp_create_purchase_order():
    user = current_user()
    try:
        result = create_purchase_order(db(), request.get_json(silent=True) or {}, user.username)
        return jsonify({"ok": True, **result}), 201 if not result["replayed"] else 200
    except (ValueError, PermissionError) as exc:
        db().rollback()
        return jsonify({"ok": False, "error": str(exc)}), 403 if isinstance(exc, PermissionError) else 400


@app.route("/api/erp/receipts/pending")
@login_required
@permission_required("estoque.inspection.receive")
@erp_feature_required
def erp_pending_receipts():
    return jsonify({"ok": True, "orders": pending_receipt_orders(db())})


@app.route("/api/erp/purchase-orders/pending-by-sku")
@login_required
@permission_required("estoque.entry.create")
@erp_feature_required
def erp_pending_purchase_orders_by_sku():
    if not po_suggestion_enabled():
        return jsonify({"ok": True, "enabled": False, "lines": []})
    sku = get_sku_by_code(db(), request.args.get("sku"), active_only=True)
    if not sku:
        return jsonify({"ok": False, "error": "COD nao cadastrado ou inativo."}), 404
    return jsonify(
        {
            "ok": True,
            "enabled": True,
            "lines": pending_purchase_order_lines_by_sku(
                db(),
                sku_id=sku.id,
                sku_code=sku.sku,
            ),
        }
    )


@app.route("/api/erp/work-orders/active")
@login_required
@permission_required("estoque.movement.view")
@erp_feature_required
def erp_active_work_orders():
    if not movement_context_feature_enabled():
        return jsonify({"ok": True, "enabled": False, "work_orders": []})
    return jsonify(
        {
            "ok": True,
            "enabled": True,
            "work_orders": active_work_orders(
                db(),
                query=request.args.get("q", ""),
                limit=request.args.get("limit", 20),
            ),
        }
    )


@app.route("/erp/recebimentos")
@login_required
@permission_required("estoque.inspection.receive")
@erp_feature_required
def erp_receipts_screen():
    return render_template("erp_recebimentos.html")


@app.route("/api/erp/receipts/confirm", methods=["POST"])
@login_required
@permission_required("estoque.inspection.receive")
@erp_feature_required
def erp_confirm_receipt():
    user = current_user()
    try:
        result = confirm_receipt(db(), request.get_json(silent=True) or {}, user.username, user.id)
        return jsonify({"ok": True, **result}), 201 if not result["replayed"] else 200
    except ValueError as exc:
        db().rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        db().rollback()
        app.logger.exception("Falha ao confirmar recebimento ERP")
        return jsonify({"ok": False, "error": "Falha transacional ao confirmar recebimento."}), 500


@app.route("/api/erp/purchase-orders/<order_id>/cancel", methods=["POST"])
@login_required
@permission_required("suprimentos.purchase.cancel")
@erp_feature_required
def erp_cancel_purchase_order(order_id):
    try:
        cancel_purchase_order(db(), order_id, current_user().username, (request.get_json(silent=True) or {}).get("motivo", ""))
        return jsonify({"ok": True})
    except (ValueError, PermissionError) as exc:
        db().rollback()
        return jsonify({"ok": False,"error":str(exc)}),403 if isinstance(exc, PermissionError) else 400


@app.route("/api/erp/purchase-orders/<order_id>/technical-close", methods=["POST"])
@login_required
@permission_required("suprimentos.purchase.technical_close")
@erp_feature_required
def erp_technical_close_purchase_order(order_id):
    payload = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **close_purchase_order_technical(
            db(), order_id, current_user().username, payload.get("motivo", "")
        )})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/erp/purchase-orders/<order_id>/technical-reopen", methods=["POST"])
@login_required
@permission_required("suprimentos.purchase.technical_close")
@erp_feature_required
def erp_technical_reopen_purchase_order(order_id):
    payload = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **reopen_purchase_order_technical(
            db(), order_id, current_user().username, payload.get("motivo", "")
        )})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/erp/purchase-orders/<order_id>/correct-number", methods=["POST"])
@login_required
@permission_required("suprimentos.purchase.edit")
@erp_feature_required
def erp_correct_purchase_order_number(order_id):
    try:
        result = correct_purchase_order_number(
            db(), order_id, current_user().username, request.get_json(silent=True) or {}
        )
        return jsonify({"ok": True, **result})
    except ValueError as exc:
        db().rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/erp/purchase-orders/<order_id>/financial-close", methods=["POST"])
@login_required
@permission_required("suprimentos.purchase.financial_close")
@erp_feature_required
def erp_financial_close_purchase_order(order_id):
    payload = request.get_json(silent=True) or {}
    try:
        if payload.get("lines"):
            result = register_purchase_order_financial_entry(
                db(), order_id, current_user().username, payload
            )
        else:
            result = close_purchase_order_financial(
                db(), order_id, current_user().username, payload.get("motivo", "")
            )
        return jsonify({"ok": True, **result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/erp/purchase-orders/<order_id>/financial-detail")
@login_required
@permission_required("suprimentos.purchase.financial_close")
@erp_feature_required
def erp_financial_detail_purchase_order(order_id):
    try:
        return jsonify({"ok": True, **purchase_order_financial_detail(db(), order_id)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404


@app.route("/api/erp/receipts/<receipt_id>/reverse", methods=["POST"])
@login_required
@permission_required("estoque.movement.cancel_any")
@erp_feature_required
def erp_reverse_receipt(receipt_id):
    user=current_user()
    try:
        payload = request.get_json(silent=True) or {}
        result = reverse_receipt(db(), receipt_id, user.username, user.id, payload.get('motivo', ''),
                                 reopen_technical=payload.get('reabrir_pedido') is True)
        return jsonify({"ok": True, **result})
    except ValueError as exc: return jsonify({"ok":False,"error":str(exc)}),400
    except Exception:
        db().rollback()
        app.logger.exception('Falha no estorno integral do recebimento')
        return jsonify({'ok': False, 'error': 'Nao foi possivel concluir o estorno. Nenhuma alteracao foi salva.'}), 500


@app.route('/erp/recebimentos/<uuid:receipt_id>/estorno', methods=['GET', 'POST'])
@login_required
@permission_required('estoque.movement.cancel_any')
@erp_feature_required
def erp_receipt_reversal(receipt_id):
    receipt_id = str(receipt_id)
    if request.method == 'POST':
        try:
            if request.form.get('confirmar_estorno') != '1':
                raise ValueError('Confirme a conferencia da nota e dos itens antes de estornar.')
            result = reverse_receipt(db(), receipt_id, current_user().username,
                                     current_user().id, request.form.get('motivo', ''),
                                     reopen_technical=request.form.get('reabrir_pedido') == '1')
            flash('Recebimento ja estava estornado; nenhum ajuste foi repetido.' if result['replayed']
                  else 'Recebimento estornado integralmente. Saldos e quantidades da O.C. recalculados; historico preservado.', 'success')
            return redirect(url_for('erp_receipt_reversal', receipt_id=receipt_id))
        except ValueError as exc:
            flash(str(exc), 'danger')
        except Exception:
            db().rollback()
            app.logger.exception('Falha no estorno integral do recebimento')
            flash('Nao foi possivel concluir o estorno. Nenhuma alteracao foi salva.', 'danger')
    try:
        detail = receipt_reversal_detail(db(), receipt_id)
    except ValueError:
        raise NotFound('Recebimento nao encontrado.')
    return render_template('erp_estorno_recebimento.html', **detail)


@app.route("/api/erp/receipts/<receipt_id>/explode-bom", methods=["POST"])
@login_required
@permission_required("estoque.movement.cancel_any")
@erp_feature_required
def erp_explode_receipt_bom(receipt_id):
    """Correct a historical assembly receipt without changing its O.C. data."""
    user = current_user()
    try:
        result = explode_confirmed_receipt_bom(
            db(), receipt_id, user.username, user.id,
            (request.get_json(silent=True) or {}).get("motivo", ""),
        )
        return jsonify({"ok": True, **result})
    except ValueError as exc:
        db().rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        db().rollback()
        app.logger.exception("Falha ao reclassificar recebimento ERP por B.O.M.")
        return jsonify({"ok": False, "error": "Falha transacional ao reclassificar B.O.M."}), 500


def _erp_internal_allowed():
    expected = os.environ.get("ERP_BACKEND_TOKEN", "").strip()
    supplied = request.headers.get("X-ERP-Backend-Token", "").strip()
    return bool(expected) and bool(supplied) and hmac.compare_digest(supplied, expected)


def _stock_availability_payload(database, raw_skus):
    """Return the live physical and available balance for requested SKUs.

    This is intentionally read-only.  The available balance follows the same
    rule as the Stock screen: physical balance minus active commitments, with
    active BAIXA movements already deducted from those commitments.
    """
    requested = []
    seen = set()
    for raw_sku in raw_skus if isinstance(raw_skus, list) else []:
        sku_code = normalize_sku(raw_sku)
        if sku_code and sku_code not in seen:
            requested.append(sku_code)
            seen.add(sku_code)

    if not requested:
        return {"items": [], "missing": []}

    rows = (
        database.query(SKU)
        .outerjoin(StockBalance)
        .filter(func.upper(SKU.sku).in_(requested))
        .all()
    )
    pending_by_sku = pending_commitments_by_sku(database, [row.id for row in rows])
    by_code = {}
    for row in rows:
        physical = to_decimal(row.balance.saldo_atual if row.balance else 0)
        committed = pending_by_sku.get(row.id, to_decimal(0))
        available = physical - committed
        by_code[normalize_sku(row.sku)] = {
            "sku": row.sku,
            "descricao": row.descricao or "",
            "unidade": row.unidade or "",
            "ativo": bool(row.active),
            "saldo_atual": decimal_to_str(physical),
            "saldo_empenhado": decimal_to_str(committed),
            "saldo_disponivel": decimal_to_str(available),
        }

    return {
        "items": [by_code[sku_code] for sku_code in requested if sku_code in by_code],
        "missing": [sku_code for sku_code in requested if sku_code not in by_code],
    }


def _erp_actor_user(database, actor):
    actor = (actor or "ERP").strip()
    supplied_id = str(request.headers.get("X-ERP-Actor-ID") or "").strip()
    if supplied_id:
        if not supplied_id.isdigit():
            return None
        user = database.get(User, int(supplied_id))
        if not user or not user.active:
            return None
        if actor and actor != "ERP" and user.username != actor:
            return None
        return user
    return (
        database.query(User)
        .filter(User.username == actor, User.active.is_(True))
        .one_or_none()
    )


from purchase_request_routes import register as register_purchase_requests
register_purchase_requests(app, db, current_user, _erp_internal_allowed,
                           _erp_actor_user, erp_feature_required, login_required)

from external_stock_routes import register as register_external_stock
register_external_stock(app, db, _erp_internal_allowed, _erp_actor_user, erp_feature_required)


@app.route("/api/erp/internal/purchase-orders", methods=["POST"])
@erp_feature_required
def erp_internal_create_purchase_order():
    if not _erp_internal_allowed(): return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    database = db(); actor = request.headers.get("X-ERP-Actor", "ERP")
    try:
        if (request.get_json(silent=True) or {}).get("purchase_request_ids") and not _erp_actor_user(database, actor):
            return jsonify({"ok": False, "error": "Solicitante autenticado inválido."}), 403
        return jsonify({"ok": True, **create_purchase_order(database, request.get_json(silent=True) or {}, actor)})
    except (ValueError, PermissionError) as exc:
        database.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 403 if isinstance(exc, PermissionError) else 400


@app.route("/api/erp/internal/purchase-orders/legacy-sync", methods=["POST"])
@erp_feature_required
def erp_internal_sync_legacy_purchase_order():
    if not _erp_internal_allowed(): return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    database = db(); actor = request.headers.get("X-ERP-Actor", "ERP")
    try:
        if (request.get_json(silent=True) or {}).get("purchase_request_ids") and not _erp_actor_user(database, actor):
            return jsonify({"ok": False, "error": "Solicitante autenticado inválido."}), 403
        return jsonify({"ok": True, **sync_legacy_purchase_order(database, request.get_json(silent=True) or {}, actor)})
    except (ValueError, PermissionError) as exc:
        database.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 403 if isinstance(exc, PermissionError) else 400


@app.route("/api/erp/internal/purchase-orders/legacy-cancel", methods=["POST"])
@erp_feature_required
def erp_internal_cancel_legacy_purchase_order():
    if not _erp_internal_allowed(): return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    payload = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **cancel_purchase_order_by_idempotency_key(
            db(), payload.get("idempotency_key"), request.headers.get("X-ERP-Actor", "ERP"), payload.get("motivo", "")
        )})
    except (ValueError, PermissionError) as exc:
        db().rollback()
        return jsonify({"ok": False, "error": str(exc)}), 403 if isinstance(exc, PermissionError) else 400


@app.route("/api/erp/internal/purchase-orders/legacy-close", methods=["POST"])
@erp_feature_required
def erp_internal_close_legacy_purchase_order():
    if not _erp_internal_allowed(): return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    payload = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **close_purchase_order_by_idempotency_key(
            db(), payload.get("idempotency_key"), request.headers.get("X-ERP-Actor", "ERP"), payload.get("motivo", "")
        )})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/erp/internal/purchase-orders/<order_id>/technical-close", methods=["POST"])
@erp_feature_required
def erp_internal_technical_close_purchase_order(order_id):
    if not _erp_internal_allowed(): return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    payload = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **close_purchase_order_technical(
            db(), order_id, request.headers.get("X-ERP-Actor", "ERP"), payload.get("motivo", "")
        )})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/erp/internal/purchase-orders/<order_id>/technical-reopen", methods=["POST"])
@erp_feature_required
def erp_internal_technical_reopen_purchase_order(order_id):
    if not _erp_internal_allowed(): return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    payload = request.get_json(silent=True) or {}
    try:
        return jsonify({"ok": True, **reopen_purchase_order_technical(
            db(), order_id, request.headers.get("X-ERP-Actor", "ERP"), payload.get("motivo", "")
        )})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/erp/internal/purchase-orders/<order_id>/correct-number", methods=["POST"])
@erp_feature_required
def erp_internal_correct_purchase_order_number(order_id):
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    database = db()
    try:
        return jsonify({"ok": True, **correct_purchase_order_number(
            database,
            order_id,
            request.headers.get("X-ERP-Actor", "ERP"),
            request.get_json(silent=True) or {},
        )})
    except ValueError as exc:
        database.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/erp/internal/purchase-orders/<order_id>/financial-close", methods=["POST"])
@erp_feature_required
def erp_internal_financial_close_purchase_order(order_id):
    if not _erp_internal_allowed(): return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    payload = request.get_json(silent=True) or {}
    try:
        if payload.get("lines"):
            result = register_purchase_order_financial_entry(
                db(), order_id, request.headers.get("X-ERP-Actor", "ERP"), payload
            )
        else:
            result = close_purchase_order_financial(
                db(), order_id, request.headers.get("X-ERP-Actor", "ERP"), payload.get("motivo", "")
            )
        return jsonify({"ok": True, **result})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/erp/internal/purchase-orders/<order_id>/financial-detail")
@erp_feature_required
def erp_internal_financial_detail_purchase_order(order_id):
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    try:
        return jsonify({"ok": True, **purchase_order_financial_detail(db(), order_id)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404


@app.route("/api/erp/internal/receipts/pending")
@erp_feature_required
def erp_internal_pending_receipts():
    if not _erp_internal_allowed(): return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    return jsonify({"ok": True, "orders": pending_receipt_orders(db())})


@app.route("/api/erp/internal/dashboard")
@erp_feature_required
def erp_internal_dashboard():
    if not _erp_internal_allowed(): return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    return jsonify({"ok": True, **purchase_orders_dashboard(db())})


@app.route("/api/erp/internal/stock/availability", methods=["POST"])
@erp_feature_required
def erp_internal_stock_availability():
    """Read live stock availability for the Suprimentos O.S. composition."""
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    payload = request.get_json(silent=True) or {}
    return jsonify({"ok": True, **_stock_availability_payload(db(), payload.get("skus"))})


@app.route("/api/erp/internal/work-orders/<work_order_id>/materials")
@erp_feature_required
def erp_internal_work_order_materials(work_order_id):
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    try:
        return jsonify({"ok": True, **work_order_materials(db(), work_order_id)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404


@app.route("/api/erp/internal/work-orders/needs")
@erp_feature_required
def erp_internal_work_order_needs():
    """Read-only consolidated needs used by the PCP report in Suprimentos.

    The Stock module remains the single source for O.S. coverage because it
    owns commitments and consumption.  No balance or movement is changed by
    this endpoint.
    """
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    try:
        return jsonify({"ok": True, **calculate_work_order_needs(db(), pending_only=True)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route(
    "/api/erp/internal/work-orders/<work_order_id>/materials/shared-consumption",
    methods=["POST"],
)
@erp_feature_required
def erp_internal_allocate_shared_commitment(work_order_id):
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    database = db()
    actor = _erp_actor_user(database, request.headers.get("X-ERP-Actor", "ERP"))
    if (
        not actor
        or "ADMIN" not in effective_roles(actor, database)
        or not can(actor, "estoque.commitment.reconcile_admin", database)
    ):
        return jsonify({"ok": False, "error": "Apenas ADMIN pode baixar saldo compartilhado por ID de empenho."}), 403
    payload = request.get_json(silent=True) or {}
    try:
        movement_id = int(payload.get("movement_id"))
        commitment = database.get(Movement, movement_id)
        baixa = allocate_shared_commitment_to_work_order(
            database,
            commitment,
            payload.get("quantidade"),
            actor.id,
            work_order_id,
            payload.get("motivo"),
            idempotency_key=payload.get("idempotency_key"),
        )
        return jsonify(
            {
                "ok": True,
                "movement_id": baixa.id,
                "related_movement_id": baixa.related_movement_id,
                "quantidade": decimal_to_str(baixa.quantidade),
                "work_order_id": str(baixa.work_order_id),
            }
        )
    except (TypeError, ValueError) as exc:
        database.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception:
        database.rollback()
        app.logger.exception("Falha ao apropriar empenho compartilhado para O.S.")
        return jsonify({"ok": False, "error": "Falha transacional ao apropriar o empenho."}), 500


@app.route("/api/erp/internal/reports/purchases-inspections.xlsx")
@erp_feature_required
def erp_internal_purchase_inspection_report():
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    output, _, _ = build_purchase_inspection_report(db())
    return send_file(
        output,
        as_attachment=True,
        download_name="Compras_Bancos_e_Inspecao_Recebimento.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/erp/relatorios/compras-inspecao.xlsx")
@login_required
@permission_required("estoque.reports.view")
@erp_feature_required
def erp_purchase_inspection_report():
    output, _, _ = build_purchase_inspection_report(db())
    return send_file(
        output,
        as_attachment=True,
        download_name="Compras_Bancos_e_Inspecao_Recebimento.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/api/erp/internal/receipts/confirm", methods=["POST"])
@erp_feature_required
def erp_internal_confirm_receipt():
    if not _erp_internal_allowed(): return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    database = db(); actor = request.headers.get("X-ERP-Actor", "ERP"); user = _erp_actor_user(database, actor)
    if not user: return jsonify({"ok": False, "error": "Usuario operacional nao encontrado."}), 409
    try:
        return jsonify({"ok": True, **confirm_receipt(database, request.get_json(silent=True) or {}, actor, user.id)})
    except ValueError as exc:
        database.rollback(); return jsonify({"ok": False, "error": str(exc)}), 400


def _erp_production_order_actor():
    database = db()
    actor = request.headers.get("X-ERP-Actor", "ERP")
    user = _erp_actor_user(database, actor)
    if not user:
        database.close()
        return None, None
    return database, user


@app.route("/api/erp/internal/production-orders", methods=["GET", "POST"])
@erp_feature_required
def erp_internal_production_orders():
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    database, user = _erp_production_order_actor()
    if not user:
        return jsonify({"ok": False, "error": "Usuario operacional nao encontrado."}), 409
    try:
        if request.method == "GET":
            return jsonify({"ok": True, **list_production_orders(database, request.args.get("status", ""))})
        result = create_production_order(database, request.get_json(silent=True) or {}, user.id)
        return jsonify({"ok": True, **result}), 200 if result.get("replayed") else 201
    except ValueError as exc:
        database.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        database.close()


@app.route("/api/erp/internal/production-orders/<order_id>")
@erp_feature_required
def erp_internal_production_order_detail(order_id):
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    database, user = _erp_production_order_actor()
    if not user:
        return jsonify({"ok": False, "error": "Usuario operacional nao encontrado."}), 409
    try:
        return jsonify({"ok": True, **production_order_detail(database, order_id)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    finally:
        database.close()


@app.route("/api/erp/internal/production-orders/<order_id>/commit", methods=["POST"])
@erp_feature_required
def erp_internal_production_order_commit(order_id):
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    database, user = _erp_production_order_actor()
    if not user:
        return jsonify({"ok": False, "error": "Usuario operacional nao encontrado."}), 409
    try:
        return jsonify({"ok": True, **commit_production_order(database, order_id, user.id)})
    except ValueError as exc:
        database.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        database.close()


@app.route("/api/erp/internal/production-orders/<order_id>/complete", methods=["POST"])
@erp_feature_required
def erp_internal_production_order_complete(order_id):
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    database, user = _erp_production_order_actor()
    if not user:
        return jsonify({"ok": False, "error": "Usuario operacional nao encontrado."}), 409
    try:
        payload = request.get_json(silent=True) or {}
        return jsonify({"ok": True, **complete_production_order(database, order_id, user.id, payload.get("quantidade"))})
    except ValueError as exc:
        database.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        database.close()


@app.route("/api/erp/internal/production-orders/<order_id>/cancel", methods=["POST"])
@erp_feature_required
def erp_internal_production_order_cancel(order_id):
    if not _erp_internal_allowed():
        return jsonify({"ok": False, "error": "Servico nao autorizado."}), 401
    database, user = _erp_production_order_actor()
    if not user:
        return jsonify({"ok": False, "error": "Usuario operacional nao encontrado."}), 409
    try:
        payload = request.get_json(silent=True) or {}
        return jsonify({"ok": True, **cancel_production_order(database, order_id, user.id, payload.get("motivo"))})
    except ValueError as exc:
        database.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        database.close()


if __name__ == "__main__":
    create_template_files(BASE_DIR)
    app.run(host="127.0.0.1", port=5000, debug=False)
