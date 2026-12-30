import os

import finnhub_budget

finnhub_budget.use_app_file()  # the live app and research downloads share one Finnhub budget; tests leave it off
from app import app  # noqa: E402
from quote_sampler import start_quote_sampler

try:
    import price_stream
except ImportError:  # part of the private Quantitator engine
    price_stream = None


def main():
    # Disable Flask's reloader so it cannot start two background samplers.
    start_quote_sampler(app)
    if price_stream:
        price_stream.start(app)
    port = int(os.getenv("APP_PORT", "5001"))
    app.run(debug=True, use_reloader=False, port=port)


if __name__ == "__main__":
    main()
