#!/bin/bash

test_http_object_search() {
    local path="audio/search-thunder.wav"
    local result
    run_s3 pub-access-id pub-key \
        "s3.put_object(Bucket='public-bucket', Key='$path', Body=b'thunder', ContentType='audio/wav')" \
        || return 1
    assert_http_code PATCH "$BASE/metadata/public-bucket/$path" 404 "anonymous metadata write denied" \
        -d '{"metadata":{"notes":"rolling storm"}}' || return 1
    assert_http_code PATCH "$BASE/metadata/public-bucket/$path" 204 "metadata saved" \
        -H 'Authorization: Bearer pub-key' -d '{"metadata":{"notes":"rolling storm","rating":4}}' \
        || return 1
    result=$(curl -fsS "$BASE/search/public-bucket" \
        -d '{"query":"rolling storm","prefix":"audio/","extension":"wav","metadata_filters":{"rating":4}}') \
        || return 1
    assert_eq "$(json_get "['objects'][0]['key']" <<< "$result")" "$path" "S3 upload searchable" \
        || return 1
    assert_http_code POST "$BASE/search/private-bucket" 404 "private search denied" -d '{}' \
        || return 1
    assert_http_code POST "$BASE/search/public-bucket" 400 "invalid query rejected" \
        -d '{"limit":51}' || return 1
    assert_http_code POST "$BASE/search/public-bucket" 400 "reversed duration range rejected" \
        -d '{"min_duration_seconds":2,"max_duration_seconds":1}' || return 1
    assert_http_code DELETE "$BASE/public-bucket/$path" 204 "delete indexed object" \
        -H 'Authorization: Bearer pub-key' || return 1
    result=$(curl -fsS "$BASE/search/public-bucket" -d '{"query":"rolling storm"}') || return 1
    assert_eq "$(json_get "['count']" <<< "$result")" "0" "deleted result is gone"
}
ALL_TESTS+=(test_http_object_search)

test_embedded_metadata_search() {
    py "$WORKDIR/tests/search_metadata_fixture.py" "$BASE" || return 1
    echo "  OK: embedded tags and file properties are searchable"
}
ALL_TESTS+=(test_embedded_metadata_search)

test_watch_bucket_files() {
    local key="reconciliation/nested/change.txt"
    local options='{"query":"change","prefix":"reconciliation/nested/"}'
    local endpoint="$BASE/search/public-bucket"
    local result
    local file="/data/public-bucket/$key"
    docker exec "$CONTAINER_NAME" python3 -c \
        'from pathlib import Path; import sys; p = Path(sys.argv[1]); p.parent.mkdir(parents=True); p.write_text("before")' \
        "$file" || return 1
    local attempt
    for attempt in 1 2 3 4 5 6; do
        result=$(curl -fsS "$endpoint" -d "$options") || return 1
        [[ "$(json_get "['count']" <<< "$result")" == 1 ]] && break
        sleep 1
    done
    assert_eq "$(json_get "['count']" <<< "$result")" "1" "copied file leaves a search entry" || return 1
    assert_eq "$(curl -fsS "$BASE/public-bucket/$key")" before "copied file is readable" || return 1
    docker exec "$CONTAINER_NAME" python3 -c \
        'from pathlib import Path; import sys; p = Path(sys.argv[1]); p.write_text("after changes")' \
        "$file" || return 1
    for attempt in 1 2 3 4 5 6; do
        result=$(curl -fsS "$endpoint" -d "$options") || return 1
        [[ "$(json_get "['objects'][0]['size']" <<< "$result")" == 13 ]] && break
        sleep 1
    done
    assert_eq "$(json_get "['objects'][0]['size']" <<< "$result")" "13" "modified file is reindexed" || return 1
    docker exec "$CONTAINER_NAME" python3 -c \
        'from pathlib import Path; import sys; p = Path(sys.argv[1]); p.unlink(); p.parent.rmdir()' \
        "$file" || return 1
    for attempt in 1 2 3 4 5 6; do
        result=$(curl -fsS "$endpoint" -d "$options") || return 1
        [[ "$(json_get "['count']" <<< "$result")" == 0 ]] && break
        sleep 1
    done
    assert_eq "$(json_get "['count']" <<< "$result")" "0" "deleted file leaves search" || return 1
    result=$(curl -fsS "$BASE/public-bucket?prefix=$key") || return 1
    assert_eq "$(json_get "['objects']" <<< "$result")" "[]" "deleted file leaves catalog"
}
ALL_TESTS+=(test_watch_bucket_files)
