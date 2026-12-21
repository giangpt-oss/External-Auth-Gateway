from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.business.adapters import stock_lines
from app.business.service import BusinessError, BusinessService, Conflict


@pytest.mark.parametrize('stock', [False, True])
def test_duplicate_commands_rejected_before_write(stock):
    service = Mock()
    service.schema.return_value = {'tax_ids': {}}
    service.record.return_value = {'id': 3, 'order_id': 1, 'picking_id': 1, 'state': 'draft'}
    lines = [{'id': 3, 'remove': True}] * 2
    with pytest.raises(BusinessError):
        if stock:
            stock_lines(service, {'lines': lines}, {'id': 1})
        else:
            BusinessService.order_lines(service, SimpleNamespace(module='purchases'), lines, {'id': 1})
    service.ctx.call.assert_not_called()


@pytest.mark.parametrize('field,changed', [
    ('order_id', 9), ('company_id', 7), ('state', 'done'), ('write_date', 'later'), ('price_unit', 12),
])
def test_stale_after_reprepare_blocks_dispatch(field, changed):
    ctx = Mock()
    ctx.selected_companies.return_value = [1]
    service = BusinessService(ctx)
    order = {'id': 1, 'order_line': [3]}
    line = {'id': 3, 'order_id': 1, 'company_id': 1, 'state': 'draft', 'write_date': 'now', 'price_unit': 10}
    snapshot = [{'model': 'purchase.order', 'id': 1, 'values': order},
                {'model': 'purchase.order.line', 'id': 3, 'values': line}]
    service.record = Mock(side_effect=[order, line, order, {**line, field: changed}])
    service.prepare = Mock(return_value={'status': 'ready', 'snapshot': snapshot,
                                        '_values': {'order_line': [(2, 3, 0)]}})
    payload = {'target_id': 1, 'company_id': 1, 'lines': [{'id': 3, 'remove': True}]}
    with pytest.raises(Conflict):
        service.execute('business.purchases.update', payload, snapshot, 'op')
    ctx.call.assert_not_called()
