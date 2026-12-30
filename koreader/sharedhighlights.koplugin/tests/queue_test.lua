local Q=dofile(arg[0]:match("(.*/)").."../queue.lua")
local function hash(s) return s end -- identity hash makes expectations inspectable
local function encode(row) return string.rep("x",#row.text+100) end
local state={pending={},sent={}}
local a={drawer="lighten",text="A quote",datetime="2026-09-29 10:00:00",pos0="/body/p[1]",pos1="/body/p[2]",page="/body/p[1]"}
local function capture() Q.capture(state,{a,{text="page bookmark"}},{title="Book",authors="Author"},"book.epub",hash,encode) end
capture()
local rows,versions=Q.batch(state,encode)
assert(#rows==1 and rows[1].text=="A quote")
assert(rows[1].created_at==a.datetime) -- Original creation time, not upload time.
Q.ack(state,{"unrelated"},versions); assert(next(state.pending))
-- Editing while an upload runs must survive acknowledgement of the old revision.
a.note="my note"; capture()
Q.ack(state,{rows[1].id},versions); assert(next(state.pending))
rows,versions=Q.batch(state,encode); assert(rows[1].note=="my note")
Q.ack(state,{rows[1].id},versions); assert(not next(state.pending))
capture(); assert(not next(state.pending))
-- Path changes do not duplicate an otherwise identical annotation.
Q.capture(state,{a},{title="Book",authors="Author"},"moved/book.epub",hash,encode)
assert(not next(state.pending))
-- Reverting to an acknowledged revision must replace an offline or in-flight edit.
a.note="B"; capture()
local sent_b, versions_b=Q.batch(state,encode)
a.note="my note"; capture()
assert(state.pending[sent_b[1].id].row.note=="my note")
Q.ack(state,{sent_b[1].id},versions_b)
assert(state.pending[sent_b[1].id].row.note=="my note")
rows,versions=Q.batch(state,encode)
Q.ack(state,{rows[1].id},versions)
assert(not next(state.pending))
for i=1,40 do state.pending[tostring(i)]={row={id=tostring(i),text=string.rep("x",40000)},revision="r"} end
rows=Q.batch(state,encode); assert(#rows<=16 and #rows*40100<524288)
local before=state.pending["1"]
Q.ack(state,{},{}); assert(state.pending["1"]==before)
-- Unicode whitespace (NBSP, ideographic space, NEL, EN/EM spaces) and whitespace-only EPUB titles.
local ustate={pending={},sent={}}
local nbsp_only={drawer="lighten",text="\194\160 \194\133\226\128\131\227\128\128\226\128\175",datetime="2026-10-01 10:00:00",pos0="/p[1]",pos1="/p[2]",page=1}
local nbsp_wrapped={drawer="lighten",text="\194\160Valid passage\227\128\128 ",datetime="2026-10-01 10:01:00",pos0="/p[3]",pos1="/p[4]",page=2}
Q.capture(ustate,{nbsp_only,nbsp_wrapped},{title="  \194\160  ",authors="Author"},"/books/fallback.epub",hash,encode,true)
local urows,uversions=Q.batch(ustate,encode)
assert(#urows==1, "NBSP-only highlight must not enqueue")
assert(urows[1].text=="Valid passage", "Unicode whitespace around text must be stripped")
assert(urows[1].book_title=="fallback.epub", "Whitespace-only EPUB title must fall back to filename")
-- Quarantine drops permanently invalid revisions and does not re-enqueue until edited.
local qid=urows[1].id
assert(Q.quarantine(ustate,{qid},uversions)==1)
assert(not next(ustate.pending))
Q.capture(ustate,{nbsp_wrapped},{title="  \194\160  ",authors="Author"},"/books/fallback.epub",hash,encode,true)
assert(not next(ustate.pending), "Quarantined revision must not immediately re-enqueue")
nbsp_wrapped.note="fixed"
Q.capture(ustate,{nbsp_wrapped},{title="  \194\160  ",authors="Author"},"/books/fallback.epub",hash,encode,true)
assert(ustate.pending[qid] and ustate.pending[qid].row.note=="fixed", "Edited highlight with new revision must re-enqueue")
-- Custom batch limit supports bisection deterministically.
local bstate={pending={},sent={}}
for i=1,6 do bstate.pending["id-"..i]={row={id="id-"..i,text="quote "..i},revision="r"..i} end
local half=Q.batch(bstate,encode,3)
assert(#half==3 and half[1].id=="id-1" and half[2].id=="id-2" and half[3].id=="id-3")
print("queue tests passed: dedup, note edit race, unknown/empty ack, path stability, byte/count limits, unicode whitespace, quarantine")
