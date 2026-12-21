"""One-shot operator recovery of a verified, uncertain Telegram feedback delivery.

Dry-run by default. Never posts an Odoo note or edits a quotation.
"""
import argparse
import json
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import get_settings
from app.models import OdooCredential, User
from app.odoo.client import OdooClient
from app.quotations.interaction import QuoteApprovalDelivery
from app.quotations.pdf_review import QuotationPdfToken, recover_unknown_feedback_delivery
from app.reporting.context import VerifiedContext
from app.security import decrypt_secret


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--order-id', type=int, required=True)
    parser.add_argument('--operator', required=True)
    parser.add_argument('--reason', required=True)
    parser.add_argument('--execute', action='store_true', help='Send one Telegram text with the existing edit button')
    args = parser.parse_args()
    settings = get_settings()
    engine = create_engine(settings.DATABASE_URL)
    sf = sessionmaker(bind=engine)
    with sf() as db:
        receipts = db.query(QuoteApprovalDelivery).filter_by(
            order_id=args.order_id, status='delivery_unknown').all()
        if len(receipts) != 1:
            raise SystemExit('Expected exactly one unknown feedback receipt; no send performed.')
        token = db.get(QuotationPdfToken, receipts[0].pdf_token)
        approver = db.get(User, token.user_id) if token else None
        credential = db.query(OdooCredential).filter_by(user_id=approver.id).first() if approver else None
        if not approver or not credential or approver.odoo_uid != receipts[0].approver_user_id:
            raise SystemExit('Approver identity mismatch; no send performed.')
        tenant, database, uid, name = approver.tenant, approver.database, approver.odoo_uid, approver.name
        company_id = receipts[0].company_id
        secret = decrypt_secret(credential.encrypted_secret, settings.ENCRYPTION_KEY)
    odoo = OdooClient(tenant, database)
    try:
        ctx = VerifiedContext(user=SimpleNamespace(id=token.user_id, tenant=tenant, database=database,
                                                    odoo_uid=uid, name=name),
                              service=SimpleNamespace(client=odoo), secret=secret,
                              company_ids=[company_id], default_company_id=company_id,
                              session_factory=sf)
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            settings=settings, session_factory=sf)))
        result = recover_unknown_feedback_delivery(
            request, ctx, order_id=args.order_id, operator=args.operator,
            reason=args.reason, execute=args.execute)
        print(json.dumps(result, ensure_ascii=False))
        if result['status'] not in (('delivered',) if args.execute else ('ready',)):
            raise SystemExit(2)
    finally:
        odoo.close()
        engine.dispose()


if __name__ == '__main__':
    main()
