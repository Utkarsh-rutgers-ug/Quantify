import finnhub_budget

finnhub_budget.use_app_file()  # shares the live app's Finnhub budget
from app import app  # noqa: E402
from quote_sampler import run_quote_sampler_worker  # noqa: E402


def main():
    run_quote_sampler_worker(app)


if __name__ == "__main__":
    main()
