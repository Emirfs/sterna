-- Helpers both halves of the Sterna plugin require; each VM runs its own copy.

local common = {}

local SCRIPTS = tern.plugin.dir .. "/../contents/scripts"

-- JSON null (`tern.json.null`, truthy) as nil.
function common.val(x: any): any
	return if x == tern.json.null then nil else x
end

function common.firstLine(text: string): string
	return string.match(text, "[^\n]+") or ""
end

-- Seconds since the epoch of an ISO 8601 time; without an offset it counts as UTC.
function common.epoch(iso: any): number?
	if type(iso) ~= "string" then
		return nil
	end
	local y, m, d, hh, mm, ss = string.match(iso, "^(%d+)-(%d+)-(%d+)T(%d+):(%d+):(%d+)")
	if not y then
		return nil
	end
	local year, month, day = tonumber(y) :: number, tonumber(m) :: number, tonumber(d) :: number
	if month <= 2 then
		year -= 1
	end
	local era = year // 400
	local yoe = year - era * 400
	local doy = (153 * (if month > 2 then month - 3 else month + 9) + 2) // 5 + day - 1
	local doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
	local sign, offsetH, offsetM = string.match(iso, "([+-])(%d%d):?(%d%d)$")
	local offset = if sign then (tonumber(offsetH) :: number) * 3600 + (tonumber(offsetM) :: number) * 60 else 0
	return (era * 146097 + doe - 719468) * 86400
		+ (tonumber(hh) :: number) * 3600
		+ (tonumber(mm) :: number) * 60
		+ (tonumber(ss) :: number)
		- (if sign == "-" then -offset else offset)
end

-- Runs a helper script from contents/scripts: `argv` is the interpreter's argv
-- prefix, a table of the caller's that this extends. `done` gets the process
-- result, or a failed one when the process can't start.
function common.python(argv: { string }, script: string, args: { string }, timeout: number, done: (ProcessResult, ...any) -> ())
	table.insert(argv, SCRIPTS .. "/" .. script)
	for _, a in args do
		table.insert(argv, a)
	end
	local ok, err = pcall(tern.process.run, argv, { timeout_ms = timeout }, done)
	if not ok then
		done({ status = -1, stdout = "", stderr = tostring(err), timed_out = false })
	end
end

-- What the window half saves, read by either half: one file per key. `tern.kv` is
-- one kv.json that each `set` rewrites whole, so the halves' writes at the same
-- moment lose keys; only the host half sets it. Values come back frozen.
common.store = {}
local STORE_DIR = tern.plugin.data .. "/window"
-- The last good content this VM saw of each key: `tern.fs.write` isn't atomic, so
-- a read can meet half a file.
local stored: { [string]: { text: string, value: any } } = {}

-- Capitals are escaped too, for file systems that ignore case. The spare takes
-- each value first, so a crash while either file is written leaves the other whole.
local function storeFile(key: string): (string, string)
	local name = string.gsub(key, "[^%l%d_-]", function(c)
		return string.format("%%%02x", string.byte(c))
	end)
	return STORE_DIR .. "/" .. name .. ".json", STORE_DIR .. "/" .. name .. ".spare.json"
end

-- A copy, as `tern.kv`'s protected tables can't be cloned.
local function frozen(v: any): any
	if type(v) ~= "table" or v == tern.json.null then
		return v
	end
	local out = {}
	for k, x in v do
		out[k] = frozen(x)
	end
	return table.freeze(out)
end

-- What a store file read as `ok, text` holds; nil when it's cut short.
local function saved(ok: boolean, text: string): { text: string, value: any }?
	local okj, data = pcall(tern.json.decode, if ok then text else "")
	return if okj and type(data) == "table" then { text = text, value = frozen(data.v) } else nil
end

function common.store.get(key: string): any
	local file, spare = storeFile(key)
	local ok, text = pcall(tern.fs.read, file)
	if not ok and not tern.fs.exists(file) then
		-- Saved by a build that kept the window's keys in `tern.kv`.
		local okv, old = pcall(tern.kv.get, key)
		return if okv then frozen(old) else nil
	end
	local last = stored[key]
	if not (last and ok and last.text == text) then
		last = saved(ok, text) or last or saved(pcall(tern.fs.read, spare))
		stored[key] = last :: any
	end
	return if last then last.value else nil
end

-- Raises when the file can't be written. nil leaves a file without `v`, which
-- keeps an older build's value in `tern.kv` from coming back.
function common.store.set(key: string, value: any)
	local file, spare = storeFile(key)
	local text = tern.json.encode({ v = value })
	local ok, current = pcall(tern.fs.read, file)
	if ok and current == text then
		return
	end
	if value == nil and not ok and not tern.fs.exists(file) then
		local okv, old = pcall(tern.kv.get, key)
		if okv and old == nil then
			return
		end
	end
	if not tern.fs.exists(STORE_DIR) then
		tern.fs.mkdir(STORE_DIR)
	end
	tern.fs.write(spare, text)
	tern.fs.write(file, text)
	stored[key] = { text = text, value = frozen(tern.json.decode(text).v) }
end

return common
