"""
app.py
Single Flask app factory. (Previously this logic was duplicated between
app.py and __init__.py with two different import styles -- consolidated
here as the one source of truth.)
"""
import os
from flask import Flask, request, send_from_directory
from dotenv import load_dotenv
from sqlalchemy import inspect, text
from models import db
from routes import api_bp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))  # reads the app's .env no matter where Python starts


def create_app():
    app = Flask(__name__, static_folder="static", static_url_path="/static")

    app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL", "sqlite:///trading.db")
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["FINNHUB_API_KEY"] = os.getenv("FINNHUB_API_KEY", "")

    db.init_app(app)
    app.register_blueprint(api_bp, url_prefix="/api")
    from news import register_commands
    register_commands(app)
    from event_study import register as register_event_study
    register_event_study(app)
    from research_case import case
    app.register_blueprint(case)
    from paper_replay import panel
    app.register_blueprint(panel)
    from market_assistant import register as register_market_assistant
    register_market_assistant(app)
    from services import register_commands as register_price_commands
    register_price_commands(app)
    try:
        from quantitator import register_commands as register_quantitator_commands
        register_quantitator_commands(app)
    except ImportError:
        pass  # the Quantitator's trading engine is private and not in the public repository

    @app.errorhandler(404)
    def not_found(error):
        if request.path.startswith("/api/"):
            return {"error": "No such API route."}, 404
        return error

    @app.route("/")
    def index():
        static_dir = os.path.join(os.path.dirname(__file__), "static")
        index_path = os.path.join(static_dir, "index.html")
        if os.path.exists(index_path):
            return send_from_directory(static_dir, "index.html")
        return {"status": "Algorithmic trading simulator API is running. See /api/health."}

    with app.app_context():
        db.create_all()
        # create_all never alters a table that already exists.
        for table, column, kind in (("quote_samples", "market_time", "DATETIME"),
                                    ("news_articles", "topic", "VARCHAR(40)")):
            if column not in {c["name"] for c in inspect(db.engine).get_columns(table)}:
                db.session.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {kind}"))
        db.session.execute(text("DROP TABLE IF EXISTS historical_prices"))  # its importer is gone
        db.session.commit()

    return app


app = create_app()
