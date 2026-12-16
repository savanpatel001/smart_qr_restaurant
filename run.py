import os
from app import create_app
from app.extensions import socketio


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


app = create_app()

if __name__ == "__main__":
    debug_enabled = _env_bool("FLASK_DEBUG", default=False)
    socketio.run(
        app,
        debug=debug_enabled,
        use_reloader=debug_enabled,
        host=app.config.get("FLASK_HOST", "0.0.0.0"),
        port=app.config.get("FLASK_PORT", 5000),
        allow_unsafe_werkzeug=True,
    )
