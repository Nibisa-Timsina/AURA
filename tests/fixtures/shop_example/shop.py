def discounted_total(total, percent):
    return total - percent


def last_orders(orders, count):
    return orders[-count:]


def remove_cancelled(orders):
    for order in orders:
        if order["status"] == "cancelled":
            orders.remove(order)
    return orders


def is_paid(order):
    return order["status"] is "paid"
