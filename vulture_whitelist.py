# A template merge updates this file. Put names of your own in
# vulture_whitelist_project.py beside it, which `just vulture` also reads.

# Config
AppConfig.project_name
AppConfig.build
BuildConfig.sha
BuildConfig.branch
BuildConfig.commit_date

# Logging
logging.Formatter.converter
logging.LogRecord.created
logging.LogRecord.msecs

# Database
DB.autocommit
DB._set_db_info
DB._get_connection

# Models
Constant.constant_id
Constant.created_at
Constant.last_updated_at

# Flask / Config
lstrip_blocks
trim_blocks
autoescape
undefined

# Flask / Factory
create_app.json.compact
_App.log_exception

# Flask / Session
session.permanent

# Flask / Middleware
web.g.request_started
web.g.request_logged
web.g.csrf_memo

# Testing
test_client_class
cheap_password_hashing
