-- Pure queue logic; acknowledgement applies only to the exact sent revision.
local Q = {}
local function scalar(v)
    if type(v) ~= "table" then return type(v)..":"..#tostring(v or "")..":"..tostring(v or "") end
    local keys, out = {}, {}
    for k in pairs(v) do keys[#keys+1] = k end
    table.sort(keys, function(a,b) return tostring(a)<tostring(b) end)
    for _, k in ipairs(keys) do out[#out+1] = scalar(k)..scalar(v[k]) end
    return table.concat(out, ";")
end
-- Match Python str.isspace() (ASCII + UTF-8 Unicode whitespace) in Lua 5.1/5.4.
local function ws_step(s, i)
    local b1 = s:byte(i)
    if not b1 then return 0 end
    if b1 == 0x20 or (b1 >= 0x09 and b1 <= 0x0d) or (b1 >= 0x1c and b1 <= 0x1f) then return 1 end
    local b2 = s:byte(i + 1)
    if b1 == 0xc2 and (b2 == 0x85 or b2 == 0xa0) then return 2 end
    local b3 = s:byte(i + 2)
    if not b3 then return 0 end
    if b1 == 0xe1 and b2 == 0x9a and b3 == 0x80 then return 3 end
    if b1 == 0xe2 and b2 == 0x80 and ((b3 >= 0x80 and b3 <= 0x8a) or b3 == 0xa8 or b3 == 0xa9 or b3 == 0xaf) then return 3 end
    if b1 == 0xe2 and b2 == 0x81 and b3 == 0x9f then return 3 end
    if b1 == 0xe3 and b2 == 0x80 and b3 == 0x80 then return 3 end
    return 0
end
function Q.strip_whitespace(s)
    if type(s) ~= "string" then return "" end
    local i, n = 1, #s
    while i <= n do
        local step = ws_step(s, i)
        if step == 0 then break end
        i = i + step
    end
    if i > n then return "" end
    local j = n
    while j >= i do
        local step = 0
        if ws_step(s, j) == 1 then
            step = 1
        elseif j - 1 >= i and ws_step(s, j - 1) == 2 then
            step = 2
        elseif j - 2 >= i and ws_step(s, j - 2) == 3 then
            step = 3
        end
        if step == 0 then break end
        j = j - step
    end
    return s:sub(i, j)
end
function Q.capture(state, annotations, props, file, hash, encode, authoritative)
    if type(annotations)~="table" then return end -- unavailable is never an empty book
    state.books=state.books or {} -- Migration preserves existing sent and pending revisions.
    local title = type(props.title) == "string" and Q.strip_whitespace(props.title) or ""
    if title == "" then title = Q.strip_whitespace(file:match("([^/]+)$") or file) end
    local author = type(props.authors) == "string" and props.authors or ""
    local book = hash(file.."\0"..title.."\0"..author)
    local known, present = state.books[book] or {}, {}
    for _, a in ipairs(annotations) do
        if a.drawer and type(a.text)=="string" then
            local id = hash(table.concat({title,author,a.datetime or "",scalar(a.pos0 or a.page),scalar(a.pos1)}, "\0"))
            local deleted_revision=hash(scalar{id=id,deleted=true})
            local stale_deleted = not authoritative and (state.sent[id]==deleted_revision
                or (state.pending[id] and state.pending[id].row.deleted))
            if not stale_deleted then
                if known[id] then present[id]=known[id] end -- Invalid/oversized live content is not a deletion.
                local text = Q.strip_whitespace(a.text)
                local note = type(a.note) == "string" and a.note or nil
                local created_at = type(a.datetime) == "string" and a.datetime or nil
                local row = {id=id,book_title=title,author=author,text=text,note=note,
                    created_at=created_at,location=type(a.page)=="table" and scalar(a.page) or tostring(a.page or "")}
                local revision = hash(scalar(row))
                if text ~= "" and title ~= "" and #text<=65536 and #title<=4096 and #author<=4096 and #(row.note or "")<=65536 and #row.location<=4096
                    and #(row.created_at or "")<=128 then
                    present[id]={book_title=title,author=author,text=text}
                    local quarantined = state.rejected and state.rejected[id] == revision
                    if state.pending[id] or (state.sent[id] ~= revision and not quarantined) then
                        state.pending[id] = {row=row,revision=revision}
                    end
                end
            end
        end
    end
    if authoritative then
        for id in pairs(known) do
            if not present[id] then
                local row={id=id,deleted=true}
                local revision=hash(scalar(row))
                if type(known[id])=="table" then
                    row.book_title, row.author, row.text = known[id].book_title, known[id].author, known[id].text
                end
                state.pending[id]={row=row,revision=revision}
            end
        end
        state.books[book]=present
    else
        -- Historical snapshots may be stale. They can seed tracking, never remove it.
        for id, metadata in pairs(present) do known[id]=metadata end
        state.books[book]=known
    end
end
-- Cover transfer has its own durable state. A thumbnail must never affect
-- highlight acknowledgement or deletion handling.
function Q.coverCapture(state, annotations, props, file, target, revision, hash)
    if type(annotations) ~= "table" or not target or not revision then return end
    local has_highlight=false
    for _, a in ipairs(annotations) do
        if a.drawer and type(a.text)=="string" and a.text:match("%S") and #a.text<=65536 then has_highlight=true; break end
    end
    if not has_highlight then return end
    state.covers=state.covers or {}
    local title=props.title
    if not title or title=="" then title=file:match("([^/]+)$") or file end
    local author=props.authors or ""
    -- Header values are percent-encoded bytes. Keep their worst case below
    -- ordinary collector header limits rather than creating an un-sendable row.
    if #title>1024 or #author>1024 then return end
    local id=hash(title.."\0"..author.."\0"..target)
    local old=state.covers[id]
    if old and (old.stored==revision or old.unavailable==revision) then return end
    state.covers[id]={id=id,target=target,file=file,title=title,author=author,revision=revision,
        stored=old and old.stored,unavailable=old and old.unavailable,
        next_attempt=old and old.next_attempt,backoff=old and old.backoff}
end
function Q.coverBatch(state, target, now)
    local wait
    now=now or 0
    for _, item in pairs(state.covers or {}) do
        if item.target==target and item.stored~=item.revision and item.unavailable~=item.revision then
            local due=(item.next_attempt or 0)-now
            if due<=0 then return item end
            if not wait or due<wait then wait=due end
        end
    end
    return nil,wait
end
function Q.coverAck(state, id, revision, sha256, unavailable)
    local item=state.covers and state.covers[id]
    if not item or item.revision~=revision then return end
    if unavailable then item.unavailable=revision
    elseif type(sha256)=="string" and sha256:match("^[0-9a-f]+$") and #sha256==64 then item.stored=revision end
    item.next_attempt=nil; item.backoff=nil
end
function Q.coverFail(state,id,revision,now)
    local item=state.covers and state.covers[id]
    if not item or item.revision~=revision then return end
    item.backoff=math.min((item.backoff or 15)*2,300)
    item.next_attempt=now+item.backoff
end
function Q.batch(state, encode, limit)
    local ids = {}
    for id in pairs(state.pending) do ids[#ids+1] = id end
    table.sort(ids, function(a, b) return tostring(a) < tostring(b) end)
    local rows, versions, size = {}, {}, 0
    local max_rows = limit or 16
    for _, id in ipairs(ids) do
        local item = state.pending[id]
        local n = #encode(item.row)
        if #rows < max_rows and size+n < 524288 then
            rows[#rows+1], versions[id], size = item.row, item.revision, size+n
        end
    end
    return rows, versions
end
function Q.ack(state, accepted, versions)
    for _, id in ipairs(accepted or {}) do
        if type(id)=="string" and versions[id] then
            state.sent[id] = versions[id]
            if state.pending[id] and state.pending[id].revision == versions[id] then state.pending[id] = nil end
        end
    end
end
function Q.quarantine(state, rejected, versions)
    local count = 0
    for _, id in ipairs(rejected or {}) do
        if type(id)=="string" and versions[id] then
            state.rejected = state.rejected or {}
            state.rejected[id] = versions[id]
            if state.pending[id] and state.pending[id].revision == versions[id] then
                state.pending[id] = nil
                count = count + 1
            end
        end
    end
    return count
end
return Q
