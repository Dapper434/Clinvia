import hmac

from flask import Blueprint, current_app, jsonify, request

from ..extensions import db
from ..reminders import push_enabled, send_due_reminders

bp = Blueprint("reminders", __name__, url_prefix="/api/reminders")


def _error_kind(err):
    """The exception's class name, plus the database's own class for driver errors.

    Only class names go back to the caller: the workflow log is public, and messages
    from the database can carry query text and patient data. The full traceback still
    goes to the server log.
    """
    kind = type(err).__name__
    orig = getattr(err, "orig", None)
    return f"{kind} ({type(orig).__name__})" if orig is not None else kind


@bp.post("/run")
def run_reminders():
    """Called by the external scheduler; authenticated with a shared secret header."""
    expected = current_app.config["REMINDER_CRON_SECRET"]
    provided = request.headers.get("X-Cron-Secret", "")
    if not expected or not hmac.compare_digest(provided, expected):
        return jsonify({"error": "Forbidden"}), 403
    if not push_enabled():
        return jsonify({"error": "Push reminders are not configured on this server"}), 503
    try:
        return jsonify(send_due_reminders())
    except Exception as err:
        # Name the failure for the scheduler (already authenticated) so the GitHub
        # Actions log says what broke instead of a bare "Internal server error".
        db.session.rollback()
        current_app.logger.exception("Dose reminder run failed")
        return jsonify({"error": "Reminder run failed", "kind": _error_kind(err)}), 500
