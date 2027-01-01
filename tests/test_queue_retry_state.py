"""Exercise retry outcomes and competing workers using only temporary SQLite."""
from dataclasses import replace
from pathlib import Path
import sqlite3
from unittest.mock import Mock

import pytest

from src import db
from src.agents import content_queue
from src.schemas.queue_schemas import CollectionMethod, PublishAttemptState
from test_content_queue_guard import queue_db, metadata, _result


TRANSIENT = 'NETWORK_TIMEOUT_BEFORE_PUBLISH'


@pytest.fixture(autouse=True)
def no_real_publisher(monkeypatch):
    publisher = Mock(side_effect=AssertionError('Real publisher is forbidden in these tests'))
    monkeypatch.setattr('src.agents.publisher.publish', publisher)
    yield publisher
    publisher.assert_not_called()


def row_at(path, row_id):
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        return dict(conn.execute('SELECT * FROM queue WHERE id=?', (row_id,)).fetchone())


@pytest.mark.parametrize('paths', [[], [Path('synthetic-card.png')]])
@pytest.mark.parametrize('error,state,retry_count', [
    ('NETWORK_TIMEOUT_BEFORE_PUBLISH', PublishAttemptState.NOT_ATTEMPTED, 1),
    ('RATE_LIMITED_BEFORE_PUBLISH', PublishAttemptState.NOT_ATTEMPTED, 1),
    ('TEMPORARY_UPSTREAM_UNAVAILABLE', PublishAttemptState.NOT_ATTEMPTED, 1),
    ('PIPELINE_PRE_PUBLISH_TRANSIENT', PublishAttemptState.NOT_ATTEMPTED, 1),
    ('CLAIM_CONTRADICTED', PublishAttemptState.NOT_ATTEMPTED, 0),
    ('UNCERTAIN_EMPTY_POST_ID', PublishAttemptState.UNKNOWN, 0),
])
def test_failures_keep_error_and_retry_disposition(queue_db, monkeypatch, paths, error, state, retry_count):
    row_id = db.enqueue_v2(metadata(), CollectionMethod.NEWS_COLLECTOR)
    failure = replace(_result(state=state, error=error), image_paths=paths, generation_succeeded=False)
    monkeypatch.setattr(content_queue, '_run_full_pipeline', Mock(return_value=failure))
    assert content_queue.publish_next() is None
    row = row_at(queue_db, row_id)
    assert row['publish_error_code'] == error
    assert row['retry_count'] == retry_count
    assert row['status'] == 'pending'


def test_pre_render_transient_stops_after_three_attempts(queue_db, monkeypatch):
    row_id = db.enqueue_v2(metadata(), CollectionMethod.NEWS_COLLECTOR)
    failure = replace(_result(error=TRANSIENT), image_paths=[], generation_succeeded=False)
    pipeline = Mock(return_value=failure)
    monkeypatch.setattr(content_queue, '_run_full_pipeline', pipeline)
    for _ in range(4):
        assert content_queue.publish_next() is None
    assert pipeline.call_count == 3
    assert row_at(queue_db, row_id)['retry_count'] == 3


@pytest.mark.parametrize('state,post_id,status', [
    ('STARTED', None, 'pending'), ('UNKNOWN', None, 'pending'),
    ('REMOTE_ID_CONFIRMED', 'synthetic-remote-id', 'pending'),
    ('REMOTE_ID_CONFIRMED', 'synthetic-remote-id', 'published'),
])
@pytest.mark.parametrize('increment,preserve', [(True, False), (True, True), (False, False)])
def test_retry_update_never_erases_existing_attempt(queue_db, state, post_id, status, increment, preserve):
    row_id = db.enqueue_v2(metadata(), CollectionMethod.NEWS_COLLECTOR)
    with sqlite3.connect(queue_db) as conn:
        conn.execute('UPDATE queue SET publish_attempt_id=?, publish_attempt_state=?, ig_post_id=?, '
                     'status=?, publish_error_code=?, publish_started_at=? WHERE id=?',
                     ('other-worker', state, post_id, status, 'PUBLISH_IN_PROGRESS', 'synthetic-start', row_id))
    before = row_at(queue_db, row_id)
    db.mark_queue_error(row_id, TRANSIENT, increment_retry=increment, preserve_attempt=preserve)
    assert row_at(queue_db, row_id) == before


@pytest.mark.parametrize('error,retries', [('CLAIM_CONTRADICTED', 0), (TRANSIENT, 3)])
def test_retry_update_does_not_reopen_blocked_or_exhausted_rows(queue_db, error, retries):
    row_id = db.enqueue_v2(metadata(), CollectionMethod.NEWS_COLLECTOR)
    with sqlite3.connect(queue_db) as conn:
        conn.execute('UPDATE queue SET publish_error_code=?, retry_count=? WHERE id=?', (error, retries, row_id))
    before = row_at(queue_db, row_id)
    db.mark_queue_error(row_id, TRANSIENT, increment_retry=True, preserve_attempt=False)
    assert row_at(queue_db, row_id) == before


@pytest.mark.parametrize('paths', [[], [Path('synthetic-card.png')]])
def test_late_transient_worker_cannot_clear_another_worker_attempt(queue_db, monkeypatch, paths):
    row_id = db.enqueue_v2(metadata(), CollectionMethod.NEWS_COLLECTOR)
    def simulate(*args):
        db.start_publish_attempt(row_id, 'other-worker', 'synthetic-start')
        return replace(_result(error=TRANSIENT), image_paths=paths, generation_succeeded=False)
    pipeline = Mock(side_effect=simulate)
    monkeypatch.setattr(content_queue, '_run_full_pipeline', pipeline)
    assert content_queue.publish_next() is None
    row = row_at(queue_db, row_id)
    assert row['publish_attempt_id'] == 'other-worker'
    assert row['publish_attempt_state'] == 'STARTED'
    assert row['publish_error_code'] == 'PUBLISH_IN_PROGRESS'
    assert row['retry_count'] == 0
    assert content_queue.publish_next() is None
    pipeline.assert_called_once()


@pytest.mark.parametrize('status,state,post_id,error,retries', [
    ('pending', 'STARTED', None, 'PUBLISH_IN_PROGRESS', 0),
    ('pending', 'UNKNOWN', None, 'UNCERTAIN_EMPTY_POST_ID', 0),
    ('pending', 'REMOTE_ID_CONFIRMED', 'synthetic-id', None, 0),
    ('published', 'REMOTE_ID_CONFIRMED', 'synthetic-id', None, 0),
    ('skipped', 'NOT_ATTEMPTED', None, None, 0),
    ('ready', 'NOT_ATTEMPTED', None, None, 0),
    ('pending', 'NOT_ATTEMPTED', None, 'CLAIM_CONTRADICTED', 0),
    ('pending', 'NOT_ATTEMPTED', None, None, 3),
])
def test_late_generation_does_not_overwrite_newer_queue_state(
    queue_db, monkeypatch, status, state, post_id, error, retries,
):
    row_id = db.enqueue_v2(metadata(), CollectionMethod.NEWS_COLLECTOR)
    before = {}
    def simulate(*args):
        with sqlite3.connect(queue_db) as conn:
            conn.execute('UPDATE queue SET status=?, publish_attempt_state=?, ig_post_id=?, '
                'publish_attempt_id=?, publish_error_code=?, retry_count=? WHERE id=?',
                (status, state, post_id, 'other-worker' if state != 'NOT_ATTEMPTED' else None,
                 error, retries, row_id))
        before.update(row_at(queue_db, row_id))
        return replace(_result(), publish_requested=False, failure_stage=None, publish_attempt_id=None)
    monkeypatch.setattr(content_queue, '_run_full_pipeline', Mock(side_effect=simulate))
    assert content_queue.publish_next(publish_to_ig=False) is None
    assert row_at(queue_db, row_id) == before


def test_generation_marks_an_unchanged_pending_row_ready(queue_db, monkeypatch):
    row_id = db.enqueue_v2(metadata(), CollectionMethod.NEWS_COLLECTOR)
    result = replace(_result(), publish_requested=False, failure_stage=None, publish_attempt_id=None)
    monkeypatch.setattr(content_queue, '_run_full_pipeline', Mock(return_value=result))
    assert content_queue.publish_next(publish_to_ig=False)['id'] == row_id
    assert row_at(queue_db, row_id)['status'] == 'ready'


def test_failed_generation_is_not_marked_ready_even_with_paths(queue_db, monkeypatch):
    row_id = db.enqueue_v2(metadata(), CollectionMethod.NEWS_COLLECTOR)
    failure = replace(_result(error='CLAIM_CONTRADICTED'), generation_succeeded=False, publish_requested=False)
    monkeypatch.setattr(content_queue, '_run_full_pipeline', Mock(return_value=failure))
    assert content_queue.publish_next(publish_to_ig=False) is None
    row = row_at(queue_db, row_id)
    assert row['status'] == 'pending'
    assert row['publish_error_code'] == 'CLAIM_CONTRADICTED'
