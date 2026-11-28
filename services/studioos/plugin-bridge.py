"""Private maintenance bridge: source snapshots and unexecuted remote drafts only.

Run inside the app guest. No network, shell command input, activation or grants.
"""
import json
import os
import sys

for line in open('/srv/studioos/config/runtime.env', encoding='utf-8'):
    if line.strip() and not line.startswith('#'):
        key, value = line.strip().split('=', 1)
        os.environ[key] = json.loads(value)
sys.path.insert(0, '/srv/studioos/current/apps/api')

from app.core.database import SessionLocal
from app.models.entities import PluginSourceChange, WorkbenchExtension, WorkbenchExtensionRevision
from app.services import plugin_development as development
from app.services.assistant_plugins import validate_upgrade


def snapshot(db):
    connection = db.connection()
    if connection.dialect.name == 'sqlite' and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql('BEGIN')
    result = {}
    for row in db.query(WorkbenchExtension).order_by(WorkbenchExtension.plugin_key).all():
        _, head, files = development._revision_files(db, row.company_id, row.plugin_key)
        if not head.source:
            raise ValueError('Plugin sources have not been archived')
        active = (db.query(WorkbenchExtensionRevision).filter_by(
            extension_id=row.id, number=row.active_revision).one() if row.active_revision else None)
        histories = [revision.source['commit'] for revision in db.query(WorkbenchExtensionRevision)
                     .filter_by(extension_id=row.id).all() if revision.source]
        result.setdefault(row.company_id, {})[row.plugin_key] = {
            'head_revision': head.number, 'head_commit': head.source['commit'],
            'head_digest': head.digest, 'source_digest': head.source['source_digest'],
            'active_revision': row.active_revision, 'active_commit': active.source['commit'] if active else None,
            'active_digest': active.digest if active else None,
            'version': row.version, 'files': files, 'history': histories}
    return result


def import_draft(db, request):
    from app.services.document_archive import fingerprint
    key, company_id, files = request['plugin_key'], request['company_id'], request['files']
    development.validate_files(files)
    manifest = development.compile_source(files, key)
    reason = 'Remote source ' + request['remote_commit'] + ':' + fingerprint(files)
    existing = db.query(PluginSourceChange).filter_by(company_id=company_id, plugin_key=key, reason=reason).first()
    if existing:
        return {'change_id': existing.id, 'status': existing.status}
    extension = development._extension(db, company_id, key)
    if (extension.version if extension else 0) != request['expected_version']:
        raise ValueError('Plugin changed during synchronization; retry with a fresh snapshot')
    if extension:
        _, head, _ = development._revision_files(db, company_id, key)
        if head.source['source_digest'] != request['base_source_digest']:
            raise ValueError('Local and remote source conflict')
    validate_upgrade(extension, manifest, db)
    created = development.create_change(db, company_id, {
        'plugin_key': key, 'expected_plugin_version': request['expected_version'],
        'title': 'Review private repository changes: ' + key, 'reason': reason,
        **({'manifest': manifest.model_dump(mode='json')} if not extension else {})}, role='maintainer')
    change = db.get(PluginSourceChange, created['change_id'])
    updates = {**{path: None for path in change.files if path not in files}, **files}
    entries = list(updates.items())
    for offset in range(0, len(entries), development.MAX_FILES):
        result = development.edit_source(db, company_id, {'change_id': change.id,
            'expected_version': change.version, 'files': dict(entries[offset:offset + development.MAX_FILES])},
            role='maintainer')
        db.refresh(change)
    db.commit()
    return {'change_id': result['change_id'], 'status': 'DRAFT', 'review_url': result['review_url']}


if __name__ == '__main__':
    request = json.load(sys.stdin)
    with SessionLocal() as db:
        if request['action'] == 'snapshot':
            result = snapshot(db)
        elif request['action'] == 'import':
            result = import_draft(db, request)
        else:
            raise ValueError('Unsupported maintenance action')
    print(json.dumps(result, ensure_ascii=False))
