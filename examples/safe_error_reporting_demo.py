"""Terminal demo for safe Jinja error reporting.

Run with:

    python examples/safe_error_reporting_demo.py
"""

from jinja2 import DictLoader
from jinja2 import Environment
from jinja2 import SafeTemplateError
from jinja2 import StrictUndefined


loader = DictLoader(
    {
        "order_email.html": (
            "Order header\n"
            "{% include 'receipt.html' %}\n"
            "Order footer\n"
        ),
        "receipt.html": "Receipt header\n{{ missing_total }}\nReceipt footer\n",
    }
)

env = Environment(
    loader=loader,
    undefined=StrictUndefined,
    safe_error_reporting=True,
    safe_template_names={
        "order_email.html": "ORDER_EMAIL",
        "receipt.html": "RECEIPT",
    },
)

try:
    env.get_template("order_email.html").render()
except SafeTemplateError as error:
    print(f"error type: {error.error_type}")
    print(f"message: {error.message}")
    print("positions (outermost to innermost):")

    for position in error.positions:
        print(f"- {position.name}:{position.lineno}")
