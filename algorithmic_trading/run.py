import os

from app import app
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
