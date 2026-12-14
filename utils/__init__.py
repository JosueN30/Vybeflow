# Flask notify utility for VybeFlow


def notify(user_id, message):
    from VybeFlowapp import Notification, db
    note = Notification(user_id=user_id, message=message)
    db.session.add(note)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
