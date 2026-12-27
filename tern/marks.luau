-- Marks on agent panes whose turn ended out of sight, "done" or "failed", until
-- their tab is shown or the agent goes on. Each window keeps its own under its own
-- key: windows that rewrote one shared map would drop each other's marks.

local common = require("./common")

-- `revision` counts the changes, for the sidebar to notice them.
local marks = { revision = 0 }

local function storeKey(cx: WindowCx): string
	return "finishedMarks:" .. cx:window_key()
end

-- The mark of each marked pane, by pane id as a string.
function marks.all(cx: WindowCx): { [string]: string }
	local map = common.store.get(storeKey(cx))
	return if type(map) == "table" then map else {}
end

local function save(cx: WindowCx, map: { [string]: string })
	common.store.set(storeKey(cx), if next(map) then map else nil)
	marks.revision += 1
end

-- Drops the marks of the panes `gone(pane id)` holds for.
local function drop(cx: WindowCx, gone: (string) -> boolean)
	local kept, dropped = {}, false
	for pane, mark in marks.all(cx) do
		if gone(pane) then
			dropped = true
		else
			kept[pane] = mark
		end
	end
	if dropped then
		save(cx, kept)
	end
end

function marks.clear(cx: WindowCx, pane: number)
	local id = tostring(pane)
	drop(cx, function(marked)
		return marked == id
	end)
end

-- An agent's turn ended, or the agent did (AgentFinishedEvent). The window API
-- doesn't tell whether Tern is the app in front: its shown tab counts as seen.
function marks.finished(cx: WindowCx, pane: number, result: string)
	local focused, shown, tab = cx.session:focused(), nil, nil
	for _, p in cx.session:panes() do
		if p.pane == focused then
			shown = p.tab
		end
		if p.pane == pane then
			tab = p.tab
		end
	end
	if (result ~= "done" and result ~= "failed") or (tab ~= nil and tab == shown) then
		marks.clear(cx, pane)
		return
	end
	local map = table.clone(marks.all(cx))
	map[tostring(pane)] = result
	save(cx, map)
end

-- The rows last seen: their revision, and the session and state of each agent in a shell pane.
local seen: { revision: any, rows: { [number]: { key: any, state: string } } }? = nil

-- The next rows seen make no mark: what came between them and the last is unknown.
function marks.forget()
	seen = nil
end

-- Tern sends `agent_finished` and `agent_state` for agent blocks only. An agent typed
-- into a shell has its turns' ends read from the host's `sidebarRows`, which don't tell
-- a failed turn from a done one. `revision` is the rows' `sidebarRevision`, nil without
-- current rows.
function marks.watch(cx: WindowCx, revision: any)
	if revision == nil then
		marks.forget()
		return
	end
	if seen and seen.revision == revision then
		return
	end
	local shells, rows = {}, {}
	for _, p in cx.session:panes() do
		shells[p.pane] = true
	end
	for _, agent in cx.agents:list() do
		shells[agent.pane] = nil
	end
	local before = if seen then seen.rows else {}
	seen = { revision = revision, rows = rows }
	for _, row in tern.kv.get("sidebarRows") or {} do
		local pane = row.pane
		if not shells[pane] or rows[pane] then
			continue
		end
		rows[pane] = { key = row.key, state = row.state }
		local was = before[pane]
		if was and was.key ~= row.key then
			-- Another session took the pane: the mark was the last one's.
			marks.clear(cx, pane)
		elseif was and was.state == row.state then
			continue
		elseif row.state == "working" or row.state == "blocked" then
			marks.clear(cx, pane)
		elseif row.state == "idle" and was and was.state == "working" then
			marks.finished(cx, pane, "done")
		end
	end
end

-- Drops the marks of the tab being shown, and of panes that are gone: `tern close`
-- from the CLI sends no `pane_closed`.
function marks.sweep(cx: WindowCx)
	if not next(marks.all(cx)) then
		return
	end
	local focused, tabs = tostring(cx.session:focused()), {}
	for _, p in cx.session:panes() do
		tabs[tostring(p.pane)] = p.tab or 0 -- a parked pane has no tab
	end
	local shown = tabs[focused]
	drop(cx, function(pane)
		local tab = tabs[pane]
		return tab == nil or (tab ~= 0 and tab == shown)
	end)
end

return marks
