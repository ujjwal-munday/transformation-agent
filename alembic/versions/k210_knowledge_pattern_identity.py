"""One stored row for each learned pattern identity."""
import json
from alembic import op
import sqlalchemy as sa

revision = 'k210_knowledge_pattern_identity'
down_revision = 'j209_feedback_jobs'
branch_labels = None
depends_on = None


def _stamp(row):
    meta = row['metadata_json']
    if isinstance(meta, str):
        meta = json.loads(meta or '{}')
    created = row['created_at']
    created_text = created.isoformat() if hasattr(created, 'isoformat') else str(created or '')
    return ((meta or {}).get('feedback_at') or created_text, row['id'])


def upgrade():
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        'SELECT id, user_id, knowledge_type, key, source, scope, metadata_json, created_at FROM knowledge_items'
    )).mappings().all()
    grouped = {}
    for row in rows:
        identity = (row['user_id'], row['knowledge_type'], row['key'], row['source'], row['scope'])
        grouped.setdefault(identity, []).append(row)
    remove = []
    for group in grouped.values():
        if len(group) < 2:
            continue
        keeper = max(group, key=_stamp)
        remove.extend(row['id'] for row in group if row['id'] != keeper['id'])
    if remove:
        bind.execute(
            sa.text('DELETE FROM knowledge_items WHERE id IN :ids').bindparams(sa.bindparam('ids', expanding=True)),
            {'ids': remove},
        )
    op.create_index(
        'uq_knowledge_pattern_identity',
        'knowledge_items',
        ['user_id', 'knowledge_type', 'key', 'source', 'scope'],
        unique=True,
    )


def downgrade():
    op.drop_index('uq_knowledge_pattern_identity', table_name='knowledge_items')
