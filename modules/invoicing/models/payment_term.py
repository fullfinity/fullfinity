from fullfinity.engine.base import *
from datetime import datetime, timedelta, date


class PaymentTerm(Model):
    _verbose_name = "Payment Term"
    name = Char(
        max_length=255,
        description="Name of the Payment Term",
        required=True,
    )
    description = Text(
        description="Detailed Description of the Payment Term",
    )
    active = Boolean(
        description="Is Active",
        default=True,
    )
    lines = OneToMany(
        "PaymentTermLine",
        related_name="payment_term",
        description="Payment Term Lines",
    )

    async def compute_total_due(self, amount: float) -> list:
        """
        Compute the payment breakdown based on the term lines.
        """
        await self.fetch_related("lines")
        payment_schedule = []
        remaining_amount = amount

        for line in sorted(self.lines, key=lambda x: x.sequence):
            if line.percentage:
                payment_amount = (line.percentage / 100) * amount
            else:
                payment_amount = remaining_amount  # For the last line or fixed amount
            remaining_amount -= payment_amount

            payment_schedule.append(
                {
                    "due_date": line.compute_due_date(),
                    "amount": payment_amount,
                    "description": line.name or self.name,
                }
            )

        return payment_schedule


class PaymentTermLine(Model):
    _verbose_name = "Payment Term Line"
    payment_term = ManyToOne(
        "PaymentTerm",
        related_name="lines",
        required=True,
        description="Payment Term",
        on_delete="CASCADE",
    )
    sequence = Integer(
        description="Sequence of Execution",
        default=10,
    )
    name = Char(
        max_length=255,
        description="Name of the Term Line",
    )
    percentage = Float(
        description="Percentage of the Total Amount",
        required=False,
    )
    fixed_amount = Float(
        description="Fixed Amount to Pay",
        required=False,
    )
    days = Integer(
        description="Number of Days for Due Payment",
        required=False,
        default=0,
    )
    due_date_computation = Selection(
        choices=["Fixed", "Days After Invoice Date"],
        description="Due Date Computation Method",
        default="Days After Invoice Date",
    )

    def compute_due_date(self) -> str:
        """
        Calculate the due date based on the line configuration.
        """
        if self.due_date_computation == "Fixed":
            # Return a fixed date (implement custom logic if needed)
            return "Fixed Date"  # Placeholder
        elif self.due_date_computation == "Days After Invoice Date":
            invoice_date = get_request_ctx("invoice_date", default=date.today().isoformat())
            return add_days_to_date(invoice_date, self.days)


def add_days_to_date(base_date: str, days: int) -> str:
    """
    Add a specified number of days to a given date.

    Args:
        base_date (str): The starting date in ISO format (YYYY-MM-DD).
        days (int): The number of days to add.

    Returns:
        str: The resulting date in ISO format (YYYY-MM-DD).
    """
    base_date_obj = datetime.strptime(base_date, "%Y-%m-%d")
    new_date_obj = base_date_obj + timedelta(days=days)
    return new_date_obj.strftime("%Y-%m-%d")
