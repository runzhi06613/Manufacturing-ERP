from django.utils.translation import gettext as _

from .models import Order, StockMovement


def _window(result):
    window = result.get("window", result)
    if not window.get("start_date"):
        return ""
    return _("北京时间 %(start)s 至 %(end)s") % {
        "start": window["start_date"], "end": window["end_date"],
    }


def _money(row, prefix="amount"):
    value = row.get(f"{prefix}_usd")
    return f"USD {value}" if value is not None else ""


def _price(row, prefix="price"):
    price = _money(row, prefix)
    unit = {"pound": _("磅"), "case": _("箱"), "unit": _("件")}.get(row.get("pricing_unit"))
    return f"{price} / {unit}" if price and unit else price


def _line_quantity(row, key="quantity"):
    if row.get("pricing_unit") in ("case", "pound"):
        return _("%(quantity)s 箱") % {"quantity": row[key]}
    return _quantity(row[key])


def _settlement(row):
    if "settlement_rate" in row:
        if row["settlement_rate"] is not None:
            label = _("结算折扣") if row["status"] == Order.Status.CLOSED else _("预计结算折扣")
            yield f"{label} {row['settlement_rate']} " + _("折")
        elif row.get("settlement_savings_usd", "0.00") != "0.00" or row["discount_usd"] != "0.00":
            yield _("未记录结算折数")
        else:
            yield _("无结算折扣")
    labels = (
        ("payable", _("应付金额")), ("settlement_savings", _("结算减免（含税）")),
        ("discount", _("税前订单折扣金额")), ("tax", _("销售税")),
        ("estimated_savings", _("预计结算减免（含税）")),
        ("estimated_payable", _("预计折后应付")), ("paid", _("实收金额")), ("balance", _("应收余额")),
    )
    yield " · ".join(f"{label} {value}" for key, label in labels if (value := _money(row, key)))


def _variant(row):
    return " · ".join(str(value) for value in (row["product"], row.get("variant"), row.get("sku")) if value)


def _quantity(units):
    return _("%(units)s 件") % {"units": units}


def _without_result(result):
    if variants := result.get("matching_variants"):
        return _("请指定其中一个 SKU：") + " / ".join(_variant(row) for row in variants)
    if names := result.get("matching_product_names"):
        return _("请指定其中一个商品：") + " / ".join(names)
    return _("在当前可查范围内未找到匹配记录。")


def _sales_curve(result):
    rows = result["rows"]
    peak = max((row["units"] for row in rows), default=0)
    yield f"{_variant(result)} · {_window(result)}"
    yield _("按结单日统计，已完成销量 %(quantity)s。") % {"quantity": _quantity(result["total_units"])}
    if peak:
        dates = [row["date"] for row in rows if row["units"] == peak]
        yield _("单日最高 %(quantity)s，日期：%(dates)s。") % {
            "quantity": _quantity(peak), "dates": "、".join(dates[:8]),
        }
        if len(dates) > 8:
            yield _("其余同销量日期及完整每日明细可在销售曲线查看。")


def _ranked_rows(result):
    for row in result["rows"]:
        parts = [_variant(row), _quantity(row["units"]), _money(row)]
        if "units_change" in row:
            parts.append(_("较上期 %(change)s") % {"change": f"{row['units_change']:+}"})
        yield " · ".join(part for part in parts if part)


def _sales(result):
    scope = result.get("filter")
    label = _("商品金额排行") if result["ranked_by"] == "amount" else _("已完成销量")
    yield " · ".join(part for part in (label, scope, _window(result)) if part)
    if result["totals"]["units"] == 0 and not result["rows"]:
        yield _("没有已完成销量。")
        return
    yield _("本期合计 %(quantity)s") % {"quantity": _quantity(result["totals"]["units"])} + " · " + _money(result["totals"])
    yield _("商品金额按订单商品行统计，未扣整单折扣，不含税。")
    yield from _ranked_rows(result)


def _purchases(result):
    yield " · ".join(part for part in (_("本人已完成订单"), result.get("filter"), _window(result)) if part)
    yield _("购买数量 %(quantity)s，金额合计 %(amount)s。") % {
        "quantity": _quantity(result["totals"]["units"]), "amount": _money(result["totals"]),
    }
    yield _("商品金额按订单商品行统计，未扣整单折扣，不含税。")
    yield from _ranked_rows(result)


def _stock(result):
    yield " · ".join(part for part in (_("出入库统计"), result.get("filter"), _window(result)) if part)
    labels = {
        "receipt": _("入库"), "outbound": _("出库合计"), "shipment": _("订单发货"),
        "issue": _("手工出库"), "count_delta": _("盘点净调整"),
    }
    yield " · ".join(f"{label} {_quantity(result['totals'][key])}" for key, label in labels.items())
    for row in result["rows"]:
        if "recorded_at" in row:
            kind = StockMovement.Kind(row["kind"]).label
            yield f"{row['recorded_at']} · {_variant(row)} · {kind} {_quantity(row['quantity_delta'])}"
        else:
            yield f"{_variant(row)} · " + " · ".join(f"{label} {_quantity(row[key])}" for key, label in labels.items())


def _factory_price_line(row, *, show_weight):
    parts = [_variant(row), _("统一售价") + " " + _price(row, "list_price")]
    if show_weight:
        parts.append(_("标称重量（磅）") + " " + (row["weight_lb"] or _("未填写")))
    return " · ".join(parts)


def _inventory(result):
    quantity = _quantity(result["totals"]["available_to_order"])
    if result["totals"]["variants"] == 1 and result["rows"]:
        quantity = _line_quantity(result["rows"][0], "available_to_order")
    yield _("匹配规格 %(count)s 个，可下单 %(quantity)s。") % {
        "count": result["totals"]["variants"], "quantity": quantity,
    }
    for row in result["rows"]:
        yield _("%(item)s：在库 %(stock)s，已占用 %(reserved)s，可下单 %(available)s。") % {
            "item": _factory_price_line(row, show_weight=True) if "list_price_usd" in row else _variant(row),
            "stock": _line_quantity(row, "on_hand"), "reserved": _line_quantity(row, "reserved"),
            "available": _line_quantity(row, "available_to_order"),
        }


def _catalog(result):
    quantity, unit = result.get("requested_quantity"), result.get("requested_unit")
    units = {"case": _("箱"), "box": _("盒"), "pack": _("包"), "bag": _("袋"), "bottle": _("瓶"),
             "can": _("罐"), "unit": _("件")}
    if quantity and unit in units:
        yield _("采购需求为 %(quantity)s %(unit)s。") % {"quantity": quantity, "unit": units[unit]}
    if not result["rows"]:
        yield _without_result(result)
    for row in result["rows"]:
        price = _price(row)
        yield "%s · %s · %s" % (_variant(row), price, _("可以购买") if row["available"] else _("暂时不可购买"))


def _product_search(result):
    if not result["rows"]:
        yield _without_result(result)
    elif result["scope"] == "factory" and result.get("detail"):
        for row in result["rows"]:
            yield _factory_price_line(row, show_weight=result["detail"] == "price_weight")
    elif result["scope"] == "factory":
        yield from _inventory(result)
    elif result["scope"] == "customer":
        yield from _catalog(result)
    else:
        for row in result["rows"]:
            yield f"{_variant(row)} · {row['number']}"


def _cart(result):
    yield _("购物车共 %(total)s 项，当前可结算 %(eligible)s 项。") % {
        "total": result["total_lines"], "eligible": result["eligible_lines"],
    }
    if result["eligible_lines"]:
        yield _("可结算商品预估小计 %(amount)s，最终金额以订单为准。") % {
            "amount": _money(result, "eligible_total"),
        }
    labels = {"available": _("可以购买"), "unavailable": _("当前数量不可购买")}
    for row in result["rows"]:
        yield " · ".join(part for part in (_variant(row), _line_quantity(row, "requested_quantity"),
                        labels[row["status"]], _price(row), _money(row, "current_subtotal")) if part)


def _incoming(result):
    totals = result["totals"]
    yield _("共 %(batches)s 批，在途 %(pending)s，已入库 %(received)s。") % {
        "batches": totals["shipments"], "pending": _quantity(totals["in_transit_units"]),
        "received": _quantity(totals["received_units"]),
    }
    for row in result["rows"]:
        yield f"{_variant(row)} · {_quantity(row['quantity'])} · " + (
            _("已入库") if row["actual_arrival"] else _("在途")
        )
        for prefix, label in (("expected_arrival", _("预计到仓时间")), ("actual_arrival", _("实际到仓时间"))):
            if row[prefix]:
                yield _("%(label)s：北京 %(beijing)s / 美东 %(east)s / 美西 %(west)s") % {
                    "label": label, "beijing": row[prefix], "east": row[prefix + "_us_eastern"],
                    "west": row[prefix + "_us_pacific"],
                }


def _order_header(row):
    return " · ".join((row["number"], row["status_label"], _quantity(row["units"]), _money(row, "order_total")))


def _orders(result):
    if "order" in result:
        order = result["order"]
        yield _order_header(order)
        yield from _settlement(order)
        for row in order["lines"]:
            yield " · ".join((_variant(row), _line_quantity(row), _price(row, "ordered_price"), _money(row)))
        for event in order["events"]:
            if event["time"]:
                yield f"{event['time']} · {event['label']}"
        return
    bases = {"closed_at": _("按结单日"), "cancelled_at": _("按取消日期"), "created_at": _("按下单日")}
    status = result["status_filter"]
    yield " · ".join(part for part in (
        _("本人订单") if result["scope"] == "own" else _("工厂订单"),
        str(Order.Status(status).label) if status != "all" else "",
        result["product_filter"], bases[result["date_basis"]], _window(result),
    ) if part)
    yield _("共 %(orders)s 笔，%(quantity)s。") % {
        "orders": result["total_orders"], "quantity": _quantity(result["total_units"]),
    }
    if result["total_orders"]:
        yield _("订单货值 %(amount)s。") % {"amount": _money(result, "total_amount")}
    for row in result["rows"]:
        yield _order_header(row)


def _finance_title(row):
    return f"{row['order_number']} · {row['currency']} {row['order_value']}"


def _finance_totals(result):
    yield _("共 %(orders)s 笔。") % {"orders": result["total_orders"]}
    for row in result["totals_by_currency"]:
        yield f"{row['currency']} {row['amount']} · " + _("%(orders)s 笔") % {"orders": row["orders"]}


def _ledger(result):
    yield f"{_('订单货值（按结单日）')} · {_window(result)}"
    yield from _finance_totals(result)
    for row in result["rows"]:
        yield f"{_finance_title(row)} · {row['completed_at']}"


def _deadline(value):
    return _("货款截止时间（北京）：%(time)s") % {"time": value or _("待核对实际发货时间")}


def _receivables(result):
    yield _("已到期货款") if result["linked_report_filters"].get("due") else _("待收货款")
    yield from _finance_totals(result)
    for row in result["rows"]:
        yield f"{_finance_title(row)} · {_deadline(row['payment_deadline'])}"


def _finance_order(result):
    yield f"{_finance_title(result)} · {result['status_label']}"
    yield from _settlement(result)
    if result["status"] == Order.Status.TRANSIT:
        yield _deadline(result["payment_deadline"])
    for row in result["rows"]:
        yield " · ".join(part for part in (
            _variant(row), row["current_category"], _line_quantity(row),
            _price({**row, "price_usd": row["unit_price"]}),
            _("小计 %(currency)s %(amount)s") % {"currency": result["currency"], "amount": row["subtotal"]},
        ) if part)


RENDERERS = {
    "sales_ranking": _sales, "product_sales_curve": _sales_curve,
    "purchase_totals": _purchases, "stock_movements": _stock, "inventory_lookup": _inventory,
    "catalog_lookup": _catalog, "cart_status": _cart, "incoming_shipments": _incoming,
    "order_history": _orders, "finance_ledger": _ledger, "finance_receivables": _receivables,
    "finance_order": _finance_order, "product_search": _product_search,
}


def render_query(name, result):
    if "error" in result:
        return _("本次查询未取得数据。请核对商品、订单号或日期范围。")
    if result.get("found") is False:
        return _without_result(result)
    lines = list(RENDERERS[name](result))
    if result.get("has_more") or result.get("lines_truncated") or result.get("order", {}).get("lines_truncated"):
        lines.append(_("打开对应页面可查看其余记录。"))
    return "\n".join(lines)
