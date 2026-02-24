"""
Variables defined in this file will be loaded by Dynaconf and populated into the Django settings module.
"""

import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEBUG = True
ALLOWED_HOSTS = ["*"]

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'request_id_filter': {
            '()': 'ansible_base.lib.logging.filters.RequestIdFilter',
        },
    },
    'formatters': {
        'simple': {'format': '%(asctime)s %(levelname)-8s [%(request_id)s]  %(name)s %(message)s'},
    },
    'handlers': {
        'console': {
            '()': 'logging.StreamHandler',
            'level': 'DEBUG',
            'formatter': 'simple',
            'filters': ['request_id_filter'],
        },
        'null': {
            '()': 'logging.NullHandler',
        },
    },
    'loggers': {
        'ansible_base': {
            'handlers': ['console'],
            'level': 'DEBUG',
        },
        'opentelemetry.exporter.otlp': {
            'handlers': ['null'],
            'propagate': False,
        },
        '': {
            'handlers': ['console'],
            'level': 'DEBUG',
            'propagate': True,
        },
    },
}
for logger in LOGGING["loggers"]:  # noqa: F405
    # We want to ensure that all loggers are at DEBUG because we have tests which validate log messages
    LOGGING["loggers"][logger]["level"] = "DEBUG"  # noqa: F405

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'rest_framework',
    'social_django',
    'ansible_base.api_documentation',
    'ansible_base.authentication',
    'ansible_base.rest_filters',
    'ansible_base.jwt_consumer',
    'ansible_base.resource_registry',
    'ansible_base.rest_pagination',
    'ansible_base.rbac',
    # oauth2_provider (upstream library) must be before ansible_base.oauth2_provider
    'oauth2_provider',
    'ansible_base.oauth2_provider',
    'test_app',
    'django_extensions',
    'debug_toolbar',
    'ansible_base.activitystream',
    'ansible_base.help_text_check',
    'ansible_base.feature_flags',
    'ansible_base.observability',
]

MIDDLEWARE = [
    'debug_toolbar.middleware.DebugToolbarMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'crum.CurrentRequestUserMiddleware',
    'ansible_base.lib.middleware.logging.LogRequestMiddleware',
    'ansible_base.lib.middleware.logging.LogTracebackMiddleware',
]

# set some vanilla social auth plugins so that we can test the social_auth based
# users in the resource registry
AUTHENTICATION_BACKENDS = [
    'ansible_base.lib.backends.prefixed_user_auth.PrefixedUserAuthBackend',
    'social_core.backends.github.GithubOAuth2',
]

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'test_app.authentication.logged_basic_auth.LoggedBasicAuthentication',
        'test_app.authentication.service_token_auth.ServiceTokenAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'ansible_base.oauth2_provider.permissions.OAuth2ScopePermission',
        'ansible_base.rbac.api.permissions.AnsibleBaseObjectPermissions',
    ],
    'DEFAULT_SCHEMA_CLASS': 'ansible_base.lib.utils.schema.DABAutoSchema',
}

# Database configuration - supports PostgreSQL (default) and MS SQL Server
# Set DB_BACKEND=mssql to use MS SQL Server
db_backend = os.getenv("DB_BACKEND", "postgresql")

if db_backend == "mssql":
    DATABASES = {
        "default": {
            "ENGINE": "ansible_base.backends.mssql",
            "HOST": os.getenv("DB_HOST", "127.0.0.1"),
            "PORT": int(os.getenv("DB_PORT", "1433")),  # tox-docker supplies its host-mapped port; local Compose uses mssqlsettings.py
            "USER": os.getenv("DB_USER", "sa"),
            "PASSWORD": os.getenv("DB_PASSWORD", "DabingPass!1234"),  # Matches tools/dev_mssql/Dockerfile; local Compose uses mssqlsettings.py
            "NAME": os.getenv("DB_NAME", "dab_db"),
            "OPTIONS": {"driver": 'ODBC Driver 18 for SQL Server', "extra_params": "Encrypt=yes;TrustServerCertificate=yes"},
        }
    }
else:
    # Host-side PostgreSQL default matches `make postgres` (55432:5432).
    # docker-compose.yml overrides DB_PORT=5432 for its internal network.
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "HOST": os.getenv("DB_HOST", "127.0.0.1"),
            "PORT": int(os.getenv("DB_PORT", "55432")),
            "USER": os.getenv("DB_USER", "dab"),
            "PASSWORD": os.getenv("DB_PASSWORD", "dabing"),
            "NAME": os.getenv("DB_NAME", "dab_db"),
        }
    }

AUTH_USER_MODEL = 'test_app.User'

ROOT_URLCONF = 'test_app.urls'


TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [os.path.join(BASE_DIR, 'test_app', 'templates')],
        "APP_DIRS": True,
        "OPTIONS": {
            'context_processors': [
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'django.template.context_processors.request',
            ]
        },
    },
]

INTERNAL_IPS = [
    "127.0.0.1",
]

DEBUG_TOOLBAR_CONFIG = {
    'HIDE_IN_STACKTRACES': (
        'socketserver',
        'threading',
        'wsgiref',
        'debug_toolbar',
        'django.core.handlers',
        'django.core.servers',
        'django.utils.decorators',
        'django.utils.deprecation',
        'django.utils.functional',
    ),
}

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'UTC'

USE_I18N = True

USE_TZ = True

DEMO_DATA_COUNTS = {'organization': 150, 'user': 379, 'team': 43, 'roledefinition': 100, 'inventory': 60, 'credential': 60}

ANSIBLE_BASE_TEAM_MODEL = 'test_app.Team'
ANSIBLE_BASE_ORGANIZATION_MODEL = 'test_app.Organization'

STATIC_ROOT = os.path.join(BASE_DIR, 'test_app', 'static_collected')
STATIC_URL = '/static/'

STATICFILES_DIRS = [
    os.path.join(BASE_DIR, 'static'),
]

CSRF_TRUSTED_ORIGINS = ['http://localhost', 'https://localhost']

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

SECRET_KEY = "asdf1234"

ANSIBLE_BASE_AUTHENTICATOR_CLASS_PREFIXES = ['ansible_base.authentication.authenticator_plugins']

ANSIBLE_BASE_RESOURCE_CONFIG_MODULE = "test_app.resource_api"

SYSTEM_USERNAME = '_system'

ANSIBLE_BASE_MANAGED_ROLE_REGISTRY = {
    'sys_auditor': {'name': "Platform Auditor"},
    'team_member': {},
    'team_admin': {},
    'org_admin': {},
    'org_member': {},
    'cow_admin': {'shortname': 'admin_base', 'model_name': 'test_app.cow', 'name': 'Cow Admin'},
    'cow_moo': {'shortname': 'action_base', 'model_name': 'test_app.cow', 'name': 'Cow Mooer', 'action': 'say_cow'},
}
ANSIBLE_BASE_ALLOW_SINGLETON_USER_ROLES = True
ANSIBLE_BASE_ALLOW_SINGLETON_TEAM_ROLES = True
ANSIBLE_BASE_RBAC_MODEL_REGISTRY = {
    "test_app.inventory": {"parent_field_name": "organization"},
    "test_app.credential": {},
    "test_app.immutabletask": {"parent_field_name": None},
}
ANSIBLE_BASE_OAUTH2_PROVIDER_PERMISSIONS_CHECK_IGNORED_VIEWS = ["drf_spectacular.views.SpectacularSwaggerView"]
ALLOW_SHARED_RESOURCE_CUSTOM_ROLES = True  # Allow making custom roles with org change permission, for example
ALLOW_LOCAL_ASSIGNING_JWT_ROLES = False

ANSIBLE_BASE_USER_VIEWSET = 'test_app.views.UserViewSet'

LOGIN_URL = "/login/login"

RESOURCE_SERVER = {
    "URL": "http://localhost",
    "SECRET_KEY": "my secret key",
    "VALIDATE_HTTPS": False,
}
RESOURCE_SERVICE_PATH = "/api/v1/service-index/"
# Backwards sync turned off, because for most of the duration of the tests
# the resource server will not actually be running
# so it will be flipped true only for specific tests that test this
RESOURCE_SERVER_SYNC_ENABLED = False

RENAMED_USERNAME_PREFIX = "dab:"

ACTIVITY_STREAM_MODELS = [
    ('test_app', 'User'),
    ('test_app', 'Animal'),
    ('test_app', 'City'),
    ('test_app', 'SecretColor'),
    ('dab_oauth2_provider', 'OAuth2AccessToken'),
    ('dab_oauth2_provider', 'OAuth2RefreshToken'),
    ('dab_oauth2_provider', 'OAuth2Application'),
    ('dab_oauth2_provider', 'OAuth2IDToken'),
]

JUST_A_TEST = 41

ANSIBLE_OBSERVABILITY_BATCH_DELAY_MS = 1000
ANSIBLE_OBSERVABILITY_CAPTURE_HEADERS = ['user-agent', 'accept-language', 'x-correlation-.*', 'x-capture-test']
