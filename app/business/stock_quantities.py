"""Stock quantities are compared per move in that move's unit."""
from decimal import Decimal, ROUND_HALF_UP

from app.business.service import BusinessError, Unsupported, identity, number


def unit(service, value):
    return service.record('uom.uom', identity(value), ['category_id', 'factor', 'rounding'])


def convert(amount, source, target):
    value = Decimal(str(number(amount)))
    if source['id'] == target['id']:
        return value
    if (not identity(source.get('category_id')) or identity(source['category_id']) != identity(target.get('category_id'))
            or not source.get('factor') or not target.get('factor')):
        raise BusinessError('Đơn vị dòng hàng không thể quy đổi sang đơn vị lệnh.')
    return value * Decimal(str(target['factor'])) / Decimal(str(source['factor']))


def rounded(value, uom):
    step = Decimal(str(number(uom.get('rounding'))))
    if not step:
        raise Unsupported('Thiếu bước làm tròn đơn vị.')
    return (value / step).quantize(Decimal(1), rounding=ROUND_HALF_UP) * step


def available(service, move):
    """Reserve outstanding returns as well as quantities already returned."""
    source = unit(service, move['product_uom'])
    product = service.record('product.product', identity(move['product_id']), ['uom_id', 'tracking'])
    target = unit(service, product['uom_id'])
    actual = move.get('quantity')
    if actual is None:
        actual = move.get('quantity_done')
    done = convert(actual, source, target)
    returned = Decimal(0)
    if 'returned_move_ids' not in move:
        raise Unsupported('Không xác định được các lệnh trả hàng trước đó.')
    for rid in move['returned_move_ids']:
        other = service.record('stock.move', rid, ['quantity', 'quantity_done', 'product_uom_qty', 'product_uom', 'state'])
        if other.get('state') == 'cancel':
            continue
        qty = other.get('quantity')
        if qty is None:
            qty = other.get('quantity_done')
        if other.get('state') != 'done':
            qty = max(number(other.get('product_uom_qty')), number(qty) if qty is not None else 0)
        returned += convert(qty, unit(service, other['product_uom']), target)
    return target, rounded(returned, target), max(Decimal(0), rounded(done - returned, target))


def prepare_delivery(service, picking, lines, choice):
    policy = service.record('stock.picking.type', identity(picking['picking_type_id']), ['create_backorder'])
    moves, totals, seen, serials, new = {}, {}, set(), set(), set()
    for mid in picking['move_ids']:
        move = service.record('stock.move', mid, ['picking_id', 'product_id', 'product_uom', 'product_uom_qty',
                                                 'location_id', 'location_dest_id', 'state'])
        if move.get('state') not in ('done', 'cancel'):
            moves[mid] = move
    for item in lines:
        if (not isinstance(item, dict) or set(item) - {'id', 'move_id', 'quantity', 'lot_id'}
                or ('id' in item) == ('move_id' in item)):
            raise BusinessError('Dòng thực hiện nhận id hoặc move_id mới, quantity, lot_id.')
        if 'id' in item:
            line = service.record('stock.move.line', item['id'], [
                'move_id', 'picking_id', 'product_id', 'lot_id', 'product_uom_id', 'location_id',
                'location_dest_id', 'quantity', 'qty_done', 'picked'])
            if identity(line.get('picking_id')) != picking['id'] or line['id'] in seen:
                raise BusinessError('Dòng thực hiện bị trùng hoặc thuộc phiếu khác.')
            seen.add(line['id'])
            service.access('stock.move.line', 'write')
            service.rules('stock.move.line', [line['id']], 'write')
            mid = identity(line.get('move_id'))
        else:
            from app.business.service import positive_id
            mid = positive_id(item['move_id'])
            service.access('stock.move.line', 'create')
            if 'lot_id' in item:
                positive_id(item['lot_id'])
            key = (mid, item.get('lot_id'))
            if key in new:
                raise BusinessError('Dòng hàng mới bị trùng.')
            new.add(key)
            line = {}
        move = moves.get(mid)
        if not move or identity(move['picking_id']) != picking['id']:
            raise BusinessError('Lệnh hàng không thuộc phiếu đang thực hiện.')
        pid = identity(move['product_id'])
        if line and identity(line.get('product_id')) != pid:
            raise BusinessError('Sản phẩm trên dòng không khớp lệnh.')
        product = service.record('product.product', pid, ['tracking', 'uom_id'])
        target = unit(service, move['product_uom'])
        source = unit(service, line['product_uom_id']) if line else target
        amount = number(item.get('quantity'))
        if rounded(Decimal(str(amount)), source) != Decimal(str(amount)):
            raise BusinessError('Số lượng không đúng bước làm tròn.')
        totals[mid] = totals.get(mid, 0) + convert(amount, source, target)
        original = identity(line.get('lot_id'))
        lot_id = item.get('lot_id', original)
        if original and lot_id != original:
            raise BusinessError('Lô/serial trên dòng đã thay đổi.')
        if lot_id:
            lot = service.record('stock.lot', lot_id, ['product_id'])
            if identity(lot['product_id']) != pid or product.get('tracking') not in ('lot', 'serial'):
                raise BusinessError('Lô/serial không thuộc sản phẩm.')
            item['lot_id'] = lot_id
        if amount and product.get('tracking') in ('lot', 'serial'):
            if not lot_id:
                raise BusinessError('Cần chọn lô/serial thật cho từng dòng thực hiện.')
            if product['tracking'] == 'serial':
                if lot_id in serials or convert(amount, source, unit(service, product['uom_id'])) != 1:
                    raise BusinessError('Mỗi serial phải có số lượng 1 hoặc 0.')
                serials.add(lot_id)
    if seen != set(picking['move_line_ids']) or set(totals) != set(moves):
        raise BusinessError('Cần chốt mọi dòng thực hiện, kể cả dòng số lượng 0.')
    remaining = {}
    for mid, move in moves.items():
        demand = Decimal(str(number(move.get('product_uom_qty'))))
        diff = rounded(demand - totals[mid], unit(service, move['product_uom']))
        if diff > 0:
            remaining[mid] = float(diff)
    preview = {'execution_lines': lines}
    missing = []
    if remaining:
        amounts = ', '.join(f'#{mid} ({qty:g})' if len(moves) > 1 else f'{qty:g}' for mid, qty in remaining.items())
        preview['notice'] = f'Tạo phiếu cho {amounts} còn lại hay kết thúc phần còn lại?'
        forced = {'always': 'create', 'never': 'cancel'}.get(policy.get('create_backorder'))
        if forced:
            label = 'luôn tạo' if forced == 'create' else 'không tạo'
            preview['notice'] = f'Odoo quy định {label} phiếu cho {amounts} còn lại.'
            if choice and choice != forced:
                raise BusinessError(preview['notice'])
        if choice not in ('create', 'cancel'):
            missing.append('options.backorder (create/cancel)')
        else:
            preview['backorder'] = choice
            if not forced:
                preview['notice'] = f'Phần còn lại: {amounts}.'
    return {'missing': missing, 'preview': preview, 'values': {'remaining': remaining}}


def enrich_lookup(service, row):
    move_ids = row.get('move_ids', [])
    line_ids = row.get('move_line_ids', [])
    row['has_more_lines'] = len(move_ids) > 30 or len(line_ids) > 50
    row['moves'], row['move_lines'] = [], []
    units = {}
    if row.get('picking_type_id'):
        policy = service.record('stock.picking.type', identity(row['picking_type_id']), ['create_backorder'])
        row['create_backorder'] = policy.get('create_backorder')
    for mid in move_ids[:30]:
        move = service.record('stock.move', mid, ['product_id', 'product_uom_qty', 'quantity', 'quantity_done',
                                                  'product_uom', 'state', 'returned_move_ids'])
        product = service.record('product.product', identity(move['product_id']), ['tracking', 'uom_id'])
        move['tracking'] = product.get('tracking')
        move['uom'] = unit(service, move['product_uom'])
        units[move['uom']['id']] = move['uom']
        if move.get('state') == 'done':
            target, returned, limit = available(service, move)
            move.update(return_uom=target, returned_quantity=float(returned), returnable_quantity=float(limit))
            units[target['id']] = target
        row['moves'].append(move)
    for lid in line_ids[:50]:
        line = service.record('stock.move.line', lid, ['product_id', 'quantity', 'qty_done', 'lot_id',
                                                       'move_id', 'product_uom_id', 'picked'])
        line['uom'] = unit(service, line['product_uom_id'])
        units[line['uom']['id']] = line['uom']
        row['move_lines'].append(line)
    row['units'] = list(units.values())


def after_write_snapshot(service):
    return [dict(item, values=service.record(item['model'], item['id'], list(item['values']), track=False))
            for item in service.snapshot.values()]


def uncertain(definition, record=None):
    return {'status': 'check_required', 'action': definition.name, 'record': record,
            'message': 'Chưa xác minh được kết quả kho. Hãy đối chiếu trên Odoo, không tự gọi lại.'}


def lines_match(service, pid, execution):
    picking = service.record('stock.picking', pid, ['move_line_ids'], track=False)
    if set(picking.get('move_line_ids', [])) != {item['id'] for item in execution['lines']}:
        return False
    for item in execution['lines']:
        line = service.record('stock.move.line', item['id'], ['quantity', 'qty_done', 'lot_id', 'picking_id',
                                                             'move_id', 'product_uom_id'], track=False)
        if (identity(line.get('picking_id')) != pid or line.get('quantity', line.get('qty_done')) != item['quantity']
                or (identity(line.get('lot_id')) or None) != item['lot_id']
                or identity(line.get('move_id')) != item['move_id']
                or identity(line.get('product_uom_id')) != item['unit']):
            return False
    return True


def expected_moves(service, remaining):
    result = []
    for mid, quantity in remaining.items():
        move = service.snapshot[('stock.move', mid)]['values']
        result.append([identity(move['product_id']), identity(move['product_uom']), quantity])
    return result


def verify_delivery(service, pid, execution, record):
    if record.get('state') != 'done' or not lines_match(service, pid, execution):
        return False
    picking = service.record('stock.picking', pid, ['backorder_ids'], track=False)
    if 'backorder_ids' not in picking:
        return False
    created = set(picking['backorder_ids']) - set(execution['previous'])
    if bool(created) != (execution['choice'] == 'create'):
        return False
    record['backorder_ids'] = sorted(created)
    actual = []
    for bid in created:
        child = service.record('stock.picking', bid, ['backorder_id', 'move_ids'], track=False)
        if identity(child.get('backorder_id')) != pid or child.get('state') == 'cancel' or not child.get('move_ids'):
            return False
        for mid in child['move_ids']:
            move = service.record('stock.move', mid, ['product_id', 'product_uom', 'product_uom_qty', 'picking_id'], track=False)
            if identity(move.get('picking_id')) != bid or move.get('state') == 'cancel':
                return False
            actual.append([identity(move.get('product_id')), identity(move.get('product_uom')), move.get('product_uom_qty')])
    return not created or sorted(actual) == sorted(execution['remaining'])


def verify_return(service, pid, payload):
    picking = service.record('stock.picking', pid, ['location_dest_id', 'move_ids'], track=False)
    if (identity(picking.get('location_dest_id')) != payload['options']['location_id']
            or picking.get('state') == 'cancel' or pid == payload['target_id']):
        return False
    expected = {item['move_id']: item['quantity'] for item in payload['lines']}
    for mid in picking.get('move_ids', []):
        move = service.record('stock.move', mid, ['origin_returned_move_id', 'product_uom_qty', 'product_id',
                                                  'product_uom', 'picking_id'], track=False)
        origin = identity(move.get('origin_returned_move_id'))
        if origin not in expected or identity(move.get('picking_id')) != pid or move.get('state') == 'cancel':
            return False
        original = service.snapshot[('stock.move', origin)]['values']
        product = service.snapshot[('product.product', identity(original['product_id']))]['values']
        if (identity(move.get('product_id')) != product['id']
                or identity(move.get('product_uom')) != identity(product['uom_id'])
                or move.get('product_uom_qty') != expected.pop(origin)):
            return False
    return not expected
