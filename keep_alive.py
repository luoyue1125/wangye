from threading import Thread
from flask import Flask

flask_app = Flask(__name__)


@flask_app.route("/")
@flask_app.route("/health")
def health_check():
    return "OK", 200


def _get_port() -> int:
    raw_port = os.getenv("PORT", "10000").strip()
    try:
        return int(raw_port)
    except ValueError:
        return 10000


def _run_flask_server() -> None:
    port = _get_port()
    try:
        logger.info("Flask 保活服务正在监听 0.0.0.0:%s", port)
        flask_app.run(
            host="0.0.0.0",
            port=port,
            debug=False,
            use_reloader=False,
            threaded=True,
        )
    except Exception as exc:
        logger.exception("Flask 保活服务启动失败: %s", exc)


def start_keep_alive_if_needed() -> None:
    if not ENABLE_KEEP_ALIVE:
        logger.info("已关闭 Flask 保活服务（ENABLE_KEEP_ALIVE=false）")
        return
    t = Thread(target=_run_flask_server, name="flask-keep-alive", daemon=True)
    t.start()
