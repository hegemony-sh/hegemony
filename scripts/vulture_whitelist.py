# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Vulture whitelist: names that are used, but in ways vulture cannot see.

Vulture (https://github.com/jendrikseipp/vulture) reads this file as one more
source to scan, so each bare name below counts as a use. It is never imported
or run. ``[tool.vulture]`` in ``pyproject.toml`` names it; ``task py:vulture``
runs the check.
"""

# ========== Pydantic model fields (accessed dynamically) ==========
# Pydantic validators and model_config are detected as unused
from pydantic import model_validator  # noqa: F401
from pydantic_settings import SettingsConfigDict  # noqa: F401

model_config  # Pydantic settings config
model_validator  # Pydantic validators

# ========== SQLAlchemy ORM attributes ==========
# Relationships and mapped columns accessed via ORM
__tablename__
__table_args__
metadata

# ========== FastAPI dependencies (injected) ==========
# These are dependency injection parameters
Depends

# ========== Temporal workflow/activity decorators ==========
# Temporal decorates these but they're called by the runtime
workflow
activity

# ========== Pytest fixtures ==========
# Fixtures are injected by pytest, appear unused
client
db_session
async_client
mock_ssh
smtp_env  # Environment setup fixtures
shoutrrr_env  # Environment setup fixtures
branch_env  # Environment setup fixtures
loop_env  # Environment setup fixtures
connect_env  # Environment setup fixtures
_clean_address_reservations  # Environment setup fixtures

# ========== Alembic migration functions ==========
upgrade
downgrade
revision
down_revision
branch_labels
depends_on

# ========== Handler registration pattern ==========
# Handlers are registered via decorator and looked up dynamically
handler_id
supported_kinds
execute


# ========== Variables used for logging/debugging ==========
step_timeout_seconds  # Used for debugging timeouts

# ========== Enum values (used in DB/API) ==========
# Enum values are stored in DB and may not be referenced in code
StepKind
FlowStatus
RunStatus
StepRunStatus
ApprovalStatus
MonitorScheduleMode

# ========== OpenTelemetry instrumentation ==========
# Instrumentation hooks called by framework
_instrument
_uninstrument
# ========== SQLAlchemy type compiler callback parameters ==========
# Required signature for @compiles decorator callbacks
element  # Type being compiled
compiler  # Dialect compiler instance
kw  # Additional keyword arguments
connection_record  # Connection pool record (event listeners)
flush_context  # Required by SQLAlchemy before_flush(session, flush_context, instances)
instances  # Required by SQLAlchemy before_flush(session, flush_context, instances)
# ========== YAML Dumper override params ==========
indentless  # Required by yaml.Emitter.increase_indent signature
# ========== Transport constructor contract (test fakes) ==========
# Fake transports must accept the exact kwargs connect() passes; the
# cancellation kwarg is contract surface, not read by the fakes.
cancellation_registry
