"""Base Django settings shared across all environments."""

from __future__ import annotations

import os
import warnings
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import environ
from celery.schedules import crontab

# --------------------------------------------------------------------------------------
# Paths & environment
# --------------------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent.parent
APPS_DIR = BASE_DIR / "trader_portal"

env = environ.Env(
    DJANGO_DEBUG=(bool, False),
    DJANGO_ALLOWED_HOSTS=(list, []),
)

ENV_FILE = BASE_DIR / ".env"
if ENV_FILE.exists():
    environ.Env.read_env(str(ENV_FILE))

LOG_DIR = Path(env("DJANGO_LOG_DIR", default=str(BASE_DIR / "logs")))


def _preparar_log_dir() -> bool:
    """Cria o diretório de log e diz se dá para escrever nele.

    Isto era um `LOG_DIR.mkdir()` solto no import do settings. Funciona
    enquanto o container roda como root; no dia em que ele deixar de rodar (ou
    num filesystem read-only) o `PermissionError` sobe no *import* — antes de
    qualquer logger existir. Resultado: gunicorn, celery e todo `manage.py`
    morrem sem dizer por quê.

    Quem depende disto é só o `macro_errors.log`, um canal secundário: o
    console já recebe tudo e o Docker o captura. Sem permissão, seguimos com
    console e avisamos — em vez de derrubar o processo por um arquivo de log.
    """
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        warnings.warn(
            f"[settings] Sem permissão para criar {LOG_DIR} ({exc}). "
            "Logs em arquivo desligados; o console continua completo.",
            RuntimeWarning,
            stacklevel=2,
        )
        return False

    if not os.access(LOG_DIR, os.W_OK):
        warnings.warn(
            f"[settings] {LOG_DIR} existe mas não é gravável. "
            "Logs em arquivo desligados; o console continua completo.",
            RuntimeWarning,
            stacklevel=2,
        )
        return False

    return True


LOG_DIR_GRAVAVEL = _preparar_log_dir()


def _decimal_env(name: str, default: str) -> Decimal:
    """Lê variável de ambiente como Decimal; aceita vírgula e usa default se inválido."""
    raw = env(name, default=default)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = default
    raw = str(raw).strip().replace(",", ".")
    try:
        return Decimal(raw)
    except Exception:
        return Decimal(default)


# --------------------------------------------------------------------------------------
# Core settings
# --------------------------------------------------------------------------------------

SECRET_KEY = env("DJANGO_SECRET_KEY", default="django-insecure-change-me")
DEBUG = env.bool("DJANGO_DEBUG", default=False)
ALLOWED_HOSTS = env.list("DJANGO_ALLOWED_HOSTS", default=[])

# --------------------------------------------------------------------------------------
# Applications & middleware
# --------------------------------------------------------------------------------------

DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

THIRD_PARTY_APPS: list[str] = [
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
]

LOCAL_APPS: list[str] = [
    "accounts",
    "trades",
    "macro",
    "payments",
    "discord_integration",
    "api",
    "mcp_server",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "trader_portal.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "trader_portal.wsgi.application"
ASGI_APPLICATION = "trader_portal.asgi.application"

# --------------------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------------------

DATABASES = {
    "default": env.db("DATABASE_URL", default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}"),
}
DATABASES["default"]["ATOMIC_REQUESTS"] = True
# Conexão reaproveitada por 60s em vez de uma nova a cada requisição. O painel
# macro faz polling de três endpoints a cada minuto por aba aberta; cada um
# abria e fechava conexão com o Postgres.
DATABASES["default"]["CONN_MAX_AGE"] = env.int("DJANGO_CONN_MAX_AGE", default=60)

# --------------------------------------------------------------------------------------
# Cache (rate limiting, etc.)
# --------------------------------------------------------------------------------------
# LocMemCache funciona para rate limiting em dev. Em produção com múltiplos workers,
# considere Redis: django.core.cache.backends.redis.RedisCache
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "smc-default",
    }
}

# django-ratelimit.
#
# Era `"test" not in sys.argv`, o que desligava a proteção em QUALQUER comando
# com a palavra `test` num argumento — `manage.py loaddata test.json` rodava sem
# rate limit. Pior: nenhum teste exercitava o rate limit, porque ele estava
# sempre desligado durante a suíte. Hoje o desligamento é explícito no `ci.py`,
# e os testes que precisam dele ligam com `override_settings`.
RATELIMIT_ENABLE = env.bool("RATELIMIT_ENABLE", default=True)

# --------------------------------------------------------------------------------------
# Email (recuperação de senha e notificações) - GoDaddy SMTP
# --------------------------------------------------------------------------------------
EMAIL_HOST_USER = env("DJANGO_EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("DJANGO_EMAIL_HOST_PASSWORD", default="")
_EMAIL_CREDENTIALS_SET = bool(EMAIL_HOST_USER and EMAIL_HOST_PASSWORD)

EMAIL_BACKEND = env(
    "DJANGO_EMAIL_BACKEND",
    default=(
        "django.core.mail.backends.smtp.EmailBackend"
        if _EMAIL_CREDENTIALS_SET
        else "django.core.mail.backends.console.EmailBackend"
    ),
)
# Sem timeout, uma conexão SMTP pendurada segura o worker do gunicorn até o
# timeout dele. O envio virou task, mas o valor vale também para o fallback
# síncrono e para qualquer outro e-mail enviado do request.
EMAIL_TIMEOUT = env.int("DJANGO_EMAIL_TIMEOUT", default=10)
DEFAULT_FROM_EMAIL = env("DJANGO_DEFAULT_FROM_EMAIL", default="noreply@smclab.com.br")
SERVER_EMAIL = env("DJANGO_SERVER_EMAIL", default=DEFAULT_FROM_EMAIL)

# SMTP GoDaddy: smtpout.secureserver.net, porta 587, TLS
EMAIL_HOST = env("DJANGO_EMAIL_HOST", default="smtpout.secureserver.net")
EMAIL_PORT = env.int("DJANGO_EMAIL_PORT", default=587)
EMAIL_USE_TLS = env.bool("DJANGO_EMAIL_USE_TLS", default=True)

# --------------------------------------------------------------------------------------
# Passwords & authentication
# --------------------------------------------------------------------------------------

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

# --------------------------------------------------------------------------------------
# Internationalisation
# --------------------------------------------------------------------------------------

LANGUAGE_CODE = env("DJANGO_LANGUAGE_CODE", default="pt-br")
TIME_ZONE = env("DJANGO_TIME_ZONE", default="America/Sao_Paulo")
USE_I18N = True
USE_TZ = True

# --------------------------------------------------------------------------------------
# Static & media files
# --------------------------------------------------------------------------------------

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS: list[Path] = [BASE_DIR / "static"]

# O antigo `STATICFILES_STORAGE` foi removido no Django 5.1: ficava aqui sem
# efeito nenhum, e o WhiteNoise servia sem manifest, sem compressão e sem
# cache-busting — depois de um deploy, o browser continuava com o CSS/JS antigo.
# O storage com manifest é definido em `prod.py`, para não exigir collectstatic
# no ambiente de desenvolvimento.
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

# --------------------------------------------------------------------------------------
# Misc
# --------------------------------------------------------------------------------------
AUTH_USER_MODEL = "accounts.User"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

CSRF_TRUSTED_ORIGINS = env.list("DJANGO_CSRF_TRUSTED_ORIGINS", default=[])
CSRF_FAILURE_VIEW = "accounts.csrf.csrf_failure"
CSRF_COOKIE_SECURE = env.bool("DJANGO_CSRF_COOKIE_SECURE", default=not DEBUG)
SESSION_COOKIE_SECURE = env.bool("DJANGO_SESSION_COOKIE_SECURE", default=not DEBUG)
CSRF_COOKIE_SAMESITE = env("DJANGO_CSRF_COOKIE_SAMESITE", default="Lax")
CSRF_COOKIE_DOMAIN = env("DJANGO_CSRF_COOKIE_DOMAIN", default=None)
SESSION_COOKIE_DOMAIN = env("DJANGO_SESSION_COOKIE_DOMAIN", default=None)
SECURE_PROXY_SSL_HEADER = env.tuple("DJANGO_SECURE_PROXY_SSL_HEADER", default=None) or None

# API do app de celular (/api/v1/). Só token, sem sessão: com SessionAuthentication
# o cookie do site valeria aqui e a API passaria a depender de CSRF.
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 20,
}
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=30),
    # Renovado a cada uso: só precisa entrar de novo quem passar 60 dias sem abrir
    # o app. O token anterior continua válido porque, se a resposta da renovação se
    # perder na rede do celular, invalidá-lo deslogaria o aluno.
    "REFRESH_TOKEN_LIFETIME": timedelta(days=60),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": False,
    # Trocar a senha encerra todos os aparelhos.
    "CHECK_REVOKE_TOKEN": True,
    # `last_login` derruba a sessão aberta no navegador (ver templates/base.html).
    "UPDATE_LAST_LOGIN": False,
}

LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "landing"

# Celery
CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://localhost:6379/0")
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default=CELERY_BROKER_URL)
CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_TASK_ALWAYS_EAGER", default=False)
CELERY_TIMEZONE = TIME_ZONE
CELERY_ENABLE_UTC = USE_TZ
# Evita warning no Celery 6+: retry de conexão com broker na inicialização
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
# Nota: `CELERY_WORKER_GRACEFUL_TIMEOUT` esteve aqui com o comentário "espera
# até 5 min para a tarefa atual terminar". A chave não existe no Celery
# (conferido em `celery.app.defaults`), então nunca fez nada — a espera real vem
# do `stop_grace_period` do docker-compose, que está em 5m no worker.
# Tarefa re-enfileirada se worker morrer antes de concluir (evita perda de coleta)
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
# Filas separadas (A9). Com um único worker `--pool=solo`, a sincronização do
# Discord das 04:00 e a coleta macro disputavam o mesmo processo: enquanto a
# sync varria os perfis, o painel macro parava de atualizar. O mesmo valia para
# o e-mail de recuperação de senha, que passou a ser task no PR-4.1 e ficaria
# atrás de um ciclo de coleta de ~150s.
#
# `celery` continua sendo a fila padrão (nada some se uma task nova não for
# roteada aqui) e é consumida pelo mesmo worker da `macro`.
CELERY_TASK_ROUTES = {
    "macro.tasks.*": {"queue": "macro"},
    "discord_integration.tasks.*": {"queue": "interativo"},
    "accounts.tasks.send_password_reset_email": {"queue": "interativo"},
}

CELERY_BEAT_SCHEDULE = {
    "macro-collect-every-5min": {
        "task": "macro.tasks.collect_macro_cycle",
        "schedule": crontab(minute="*/5"),  # 00,05,10...
        # Um ciclo de coleta pode passar de 5 minutos (Playwright em várias
        # fontes). Sem `expires`, o Beat continua enfileirando e a fila só
        # cresce: quando o worker vaza, executa uma rajada de coletas atrasadas,
        # todas com `measurement_time = agora`, gerando buckets pulados e
        # ciclos duplicados. Com 4 minutos, a coleta que não conseguiu começar
        # a tempo é descartada e esperamos o próximo agendamento.
        "options": {"expires": 240},
    },
    # Sessões expiradas não somem sozinhas do banco. Roda antes da coleta do
    # dia começar a pesar e depois da limpeza do macro.
    "clear-expired-sessions-daily": {
        "task": "accounts.tasks.clear_expired_sessions",
        "schedule": crontab(minute=50, hour=3),
        "options": {"expires": 3600},
    },
    "discord-sync-daily": {
        "task": "discord_integration.tasks.sync_all_discord_roles",
        "schedule": crontab(minute=0, hour=4),
    },
    # De hora em hora, nao 1x/dia: `Profile.plan` e o campo bruto, e ate a task
    # rodar ele mostra um plano ja vencido como se estivesse ativo. As views usam
    # `active_plan()` e ja tratam a expiracao, mas o admin e os relatorios leem o
    # campo direto.
    "downgrade-expired-plans-hourly": {
        "task": "accounts.tasks.downgrade_expired_plans",
        "schedule": crontab(minute=10),
        "options": {"expires": 1800},
    },
    # Limpeza das variacoes macro antigas. Roda as 03:30, antes da sincronizacao
    # do Discord (04:00) e do downgrade de planos (05:00), e fora do horario de
    # mercado, quando a coleta esta parada.
    "macro-purge-variations-daily": {
        "task": "macro.tasks.purge_old_macro_variations",
        "schedule": crontab(minute=30, hour=3),
        "options": {"expires": 3600},
    },
}

# Por quantos dias guardar as variacoes individuais do painel macro.
# O painel usa dados recentes; o historico de longo prazo vive em MacroScore,
# que e pequeno e nao e apagado.
MACRO_VARIATION_RETENTION_DAYS = env.int("MACRO_VARIATION_RETENTION_DAYS", default=90)

# --------------------------------------------------------------------------------------
# Mercado Pago (pagamentos)
# --------------------------------------------------------------------------------------
MERCADOPAGO_ACCESS_TOKEN = env("MERCADOPAGO_ACCESS_TOKEN", default="")
MERCADOPAGO_PUBLIC_KEY = env("MERCADOPAGO_PUBLIC_KEY", default="")
MERCADOPAGO_CURRENCY = env("MERCADOPAGO_CURRENCY", default="BRL")
MERCADOPAGO_BACK_URL = env("MERCADOPAGO_BACK_URL", default="")
MERCADOPAGO_WEBHOOK_URL = env("MERCADOPAGO_WEBHOOK_URL", default="")
MERCADOPAGO_WEBHOOK_SECRET = env("MERCADOPAGO_WEBHOOK_SECRET", default="")
MERCADOPAGO_TEST_PAYER_EMAIL = env("MERCADOPAGO_TEST_PAYER_EMAIL", default="")
MERCADOPAGO_TRIAL_DAYS = env.int("MERCADOPAGO_TRIAL_DAYS", default=7)
# Folga apos a data de cobranca antes de o plano cair. Absorve atraso de webhook,
# retentativa de cartao e fim de semana.
MERCADOPAGO_GRACE_DAYS = env.int("MERCADOPAGO_GRACE_DAYS", default=3)
MERCADOPAGO_PREMIUM_PLUS_MONTHLY_PRICE = env(
    "MERCADOPAGO_PREMIUM_PLUS_MONTHLY_PRICE", default="250.00"
)
MERCADOPAGO_PREMIUM_PLUS_QUARTERLY_PRICE = env(
    "MERCADOPAGO_PREMIUM_PLUS_QUARTERLY_PRICE", default="600.00"
)
MERCADOPAGO_PREMIUM_PLUS_SEMIANNUAL_PRICE = env(
    "MERCADOPAGO_PREMIUM_PLUS_SEMIANNUAL_PRICE", default="1000.00"
)
MERCADOPAGO_PREMIUM_PLUS_ANNUAL_PRICE = env(
    "MERCADOPAGO_PREMIUM_PLUS_ANNUAL_PRICE", default="1800.00"
)
MERCADOPAGO_PLANS = {
    "basic_monthly": {
        "plan": "basic",
        "label": "Basic Mensal",
        "amount": _decimal_env("MERCADOPAGO_BASIC_MONTHLY_PRICE", "79.90"),
        "frequency": 1,
        "frequency_type": "months",
        "duration_days": 30,
        "billing_type": "subscription",
    },
    "basic_annual": {
        "plan": "basic",
        "label": "Basic Anual",
        "amount": _decimal_env("MERCADOPAGO_BASIC_ANNUAL_PRICE", "280.00"),
        "frequency": 12,
        "frequency_type": "months",
        "duration_days": 365,
        "billing_type": "one_time",
    },
    "premium_monthly": {
        "plan": "premium",
        "label": "Premium Mensal",
        "amount": _decimal_env("MERCADOPAGO_PREMIUM_MONTHLY_PRICE", "129.90"),
        "frequency": 1,
        "frequency_type": "months",
        "duration_days": 30,
        "billing_type": "subscription",
    },
    "premium_annual": {
        "plan": "premium",
        "label": "Premium Anual",
        "amount": _decimal_env("MERCADOPAGO_PREMIUM_ANNUAL_PRICE", "589.50"),
        "frequency": 12,
        "frequency_type": "months",
        "duration_days": 365,
        "billing_type": "one_time",
    },
    "premium_plus_monthly": {
        "plan": "premium_plus",
        "label": "Premium Plus Mensal",
        "amount": _decimal_env("MERCADOPAGO_PREMIUM_PLUS_MONTHLY_PRICE", "250.00"),
        "frequency": 1,
        "frequency_type": "months",
        "duration_days": 30,
        "billing_type": "subscription",
    },
    "premium_plus_quarterly": {
        "plan": "premium_plus",
        "label": "Premium Plus Trimestral",
        "amount": _decimal_env("MERCADOPAGO_PREMIUM_PLUS_QUARTERLY_PRICE", "600.00"),
        "frequency": 3,
        "frequency_type": "months",
        "duration_days": 90,
        "billing_type": "one_time",
    },
    "premium_plus_semiannual": {
        "plan": "premium_plus",
        "label": "Premium Plus Semestral",
        "amount": _decimal_env("MERCADOPAGO_PREMIUM_PLUS_SEMIANNUAL_PRICE", "1000.00"),
        "frequency": 6,
        "frequency_type": "months",
        "duration_days": 180,
        "billing_type": "one_time",
    },
    "premium_plus_annual": {
        "plan": "premium_plus",
        "label": "Premium Plus Anual",
        "amount": _decimal_env("MERCADOPAGO_PREMIUM_PLUS_ANNUAL_PRICE", "1800.00"),
        "frequency": 12,
        "frequency_type": "months",
        "duration_days": 365,
        "billing_type": "one_time",
    },
    "premium_plus_test": {
        "plan": "premium_plus",
        "label": "Premium Plus Teste",
        "amount": _decimal_env("MERCADOPAGO_PREMIUM_PLUS_TEST_PRICE", "5.00"),
        "frequency": 1,
        "frequency_type": "months",
        "duration_days": 30,
        "billing_type": "one_time",
        "hidden": True,
    },
}
MERCADOPAGO_USE_SANDBOX = env.bool("MERCADOPAGO_USE_SANDBOX", default=DEBUG)

# Assinaturas do Google Play e da App Store
REVENUECAT_SECRET_KEY = env("REVENUECAT_SECRET_KEY", default="")
REVENUECAT_WEBHOOK_TOKEN = env("REVENUECAT_WEBHOOK_TOKEN", default="")

# --------------------------------------------------------------------------------------
# Discord
# --------------------------------------------------------------------------------------
DISCORD_CLIENT_ID = env("DISCORD_CLIENT_ID", default="")
DISCORD_CLIENT_SECRET = env("DISCORD_CLIENT_SECRET", default="")
DISCORD_REDIRECT_URI = env("DISCORD_REDIRECT_URI", default="")
DISCORD_BOT_TOKEN = env("DISCORD_BOT_TOKEN", default="")
DISCORD_GUILD_ID = env("DISCORD_GUILD_ID", default="")
DISCORD_ROLE_BASIC_ID = env("DISCORD_ROLE_BASIC_ID", default="")
DISCORD_ROLE_PREMIUM_ID = env("DISCORD_ROLE_PREMIUM_ID", default="")
DISCORD_ROLE_PREMIUM_PLUS_ID = env("DISCORD_ROLE_PREMIUM_PLUS_ID", default="")

# --------------------------------------------------------------------------------------
# Conector de IA (MCP): o assinante liga o próprio Claude ou ChatGPT ao diário
# --------------------------------------------------------------------------------------
# Origem pública fixa. Vazio: vem do endereço que a pessoa está usando.
MCP_PUBLIC_URL = env("MCP_PUBLIC_URL", default="")
MCP_SERVER_VERSION = "1.0.0"
# Para onde a autorização pode voltar. Termina em "/" = prefixo (o ChatGPT põe um id
# depois); senão, igual. Loopback (http://localhost) é para programas de desktop.
MCP_ALLOWED_REDIRECT_URIS = env.list(
    "MCP_ALLOWED_REDIRECT_URIS",
    default=[
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
        "https://chatgpt.com/connector_platform_oauth_redirect",
        "https://chatgpt.com/connector/oauth/",
    ],
)
MCP_ALLOW_LOOPBACK_REDIRECT = env.bool("MCP_ALLOW_LOOPBACK_REDIRECT", default=True)
MCP_REGISTRATIONS_PER_HOUR = env.int("MCP_REGISTRATIONS_PER_HOUR", default=300)
# Por assinante. O site tem poucos workers: uma IA em laço não pode ocupar todos.
MCP_CALLS_RATE = env("MCP_CALLS_RATE", default="60/m")
MCP_CODE_TTL_SECONDS = 300
MCP_ACCESS_TOKEN_TTL_SECONDS = 3600
# Renovado a cada uso: só precisa conectar de novo quem passar 90 dias sem usar.
MCP_REFRESH_TOKEN_TTL_SECONDS = 90 * 86400
MCP_REFRESH_REUSE_GRACE_SECONDS = 60

# Análise do dashboard global, só da equipe (OpenAI GPT-4o mini)
OPENAI_API_KEY = env("OPENAI_API_KEY", default="")
OPENAI_ANALYTICS_MODEL = env("OPENAI_ANALYTICS_MODEL", default="gpt-4o-mini")

# --------------------------------------------------------------------------------------
# Logging — fragmento para eventos JSON (macro observability)
# --------------------------------------------------------------------------------------
# log_event() já serializa a mensagem; o formatter só repassa %(message)s.
# Usar merge_macro_into_logging() em prod/dev/ci para não substituir o restante da config.

MACRO_STRUCTURED_LOGGING = {
    "formatters": {
        "message_only": {
            "format": "%(message)s",
        },
    },
    "handlers": {
        "macro_structured_console": {
            "class": "logging.StreamHandler",
            "formatter": "message_only",
        },
    },
    "loggers": {
        # `macro_file` (só ERROR) é acrescentado em prod.py. Sem ele aqui, estes
        # loggers com `propagate: False` nunca chegavam ao handler de arquivo do
        # logger pai `macro`, e o macro_errors.log ficava sempre vazio.
        "macro.tasks": {
            "handlers": ["macro_structured_console"],
            "level": env("MACRO_LOG_LEVEL", default="INFO"),
            "propagate": False,
        },
        "macro.services.collector": {
            "handlers": ["macro_structured_console"],
            "level": env("MACRO_LOG_LEVEL", default="INFO"),
            "propagate": False,
        },
    },
}


def add_macro_file_handler(cfg):
    """Acrescenta o handler de arquivo aos loggers do macro (usado em prod)."""
    for nome in ("macro.tasks", "macro.services.collector"):
        logger_cfg = cfg.get("loggers", {}).get(nome)
        if logger_cfg and "macro_file" not in logger_cfg.get("handlers", []):
            logger_cfg["handlers"] = [*logger_cfg["handlers"], "macro_file"]
    return cfg


def merge_macro_into_logging(cfg):
    """Junta MACRO_STRUCTURED_LOGGING a um dict LOGGING existente (deep copy)."""
    from copy import deepcopy

    out = deepcopy(cfg)
    out.setdefault("formatters", {}).update(MACRO_STRUCTURED_LOGGING["formatters"])
    out.setdefault("handlers", {}).update(MACRO_STRUCTURED_LOGGING["handlers"])
    out.setdefault("loggers", {}).update(MACRO_STRUCTURED_LOGGING["loggers"])
    return out


# Livros recomendados na análise (links de compra)
BOOK_SMART_MONEY_CONCEPT_URL = env("BOOK_SMART_MONEY_CONCEPT_URL", default="")
BOOK_BLACK_BOOK_URL = env("BOOK_BLACK_BOOK_URL", default="")
