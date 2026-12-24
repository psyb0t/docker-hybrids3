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
    assert_http_code DELETE "$BASE/public-bucket/$path" 204 "delete indexed object" \
        -H 'Authorization: Bearer pub-key' || return 1
    result=$(curl -fsS "$BASE/search/public-bucket" -d '{"query":"rolling storm"}') || return 1
    assert_eq "$(json_get "['count']" <<< "$result")" "0" "deleted result is gone"
}
ALL_TESTS+=(test_http_object_search)

test_embedded_metadata_search() {
    py "$WORKDIR/tests/search_metadata_fixture.py" "$BASE" || return 1
    echo "  OK: MP3, WAV, PNG, DOCX and PDF tags are searchable"
}
ALL_TESTS+=(test_embedded_metadata_search)
