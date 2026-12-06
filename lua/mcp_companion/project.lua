--- mcp-companion.nvim — Project-directory configuration
---
--- A chat's project settings for the combiner live in the combiner's own
--- project files: ``.mcp-combiner.json`` by default (the combiner's
--- ``projectFiles`` can name others; see M.set_project_files), found walking
--- up from the chat's folder and merged outermost first (design
--- 01M94FE369TJT705K0TFEJJHRE). Shaped like the combiner's servers.json:
---
---     {
---       "servers": { "jina": { "disabled": true } },  // disables add up across layers
---       "onlyServers": ["github", "gws"],              // allow list: replaces an inherited one
---       "sampling": "no",                              // yes | ask | no, or {mode, context}: narrows
---       "clients": { "<adapter>": { ...same keys... } }, // per-adapter overrides
---       "tool_system_prompts": false,                  // Neovim-only keys, as before
---       "auto_approve": { "github": true }
---     }
---
--- A project can only narrow: disables add up, sampling only goes yes -> ask
--- -> no and context only on -> off; the combiner narrows again by its root.
--- The retired ``.mcp-companion.json`` (keys allowed_servers /
--- disabled_servers / adapters) is still read, with a one-time notice.
---
--- The discovery is stateless: every chat-session-init re-reads the files so
--- changes take effect without reloading Neovim.
---
--- @module mcp_companion.project

local M = {}

local DEFAULT_PROJECT_FILE = ".mcp-combiner.json"
local LEGACY_PROJECT_FILE = ".mcp-companion.json"

--- The file names to look for (the combiner's ``projectFiles``).
local project_files = { DEFAULT_PROJECT_FILE }

local log = require("mcp_companion.log")

--- Use the combiner's ``projectFiles`` (GET /sessions/project-config).
--- @param names string[]
function M.set_project_files(names)
    if type(names) == "table" and #names > 0 then
        project_files = vim.deepcopy(names)
    end
end

--- @return string[]
function M.project_files()
    return vim.deepcopy(project_files)
end

--- @param path string
--- @return boolean
local function is_legacy(path)
    return vim.fs.basename(path) == LEGACY_PROJECT_FILE and not vim.tbl_contains(project_files, LEGACY_PROJECT_FILE)
end

local warned_legacy = {}

--- @param path string
local function notice_legacy(path)
    if warned_legacy[path] then
        return
    end
    warned_legacy[path] = true
    vim.schedule(function()
        vim.notify(
            string.format(
                "mcp-companion: %s is retired; rename it to %s (and see the README for the new keys)",
                path,
                project_files[1] or DEFAULT_PROJECT_FILE
            ),
            vim.log.levels.WARN
        )
    end)
end

--- Every project file in scope for *start_dir*, outermost first.
--- @param start_dir? string Defaults to vim.fn.getcwd().
--- @return string[] paths
function M.find_files(start_dir)
    local dir = start_dir or vim.fn.getcwd()
    if not dir or dir == "" then
        return {}
    end
    local dirs = { dir }
    for parent in vim.fs.parents(dir) do
        table.insert(dirs, parent)
    end
    local out = {}
    for i = #dirs, 1, -1 do
        for _, name in ipairs(project_files) do
            local path = vim.fs.joinpath(dirs[i], name)
            local st = vim.uv.fs_stat(path)
            if st and st.type == "file" then
                table.insert(out, path)
            end
        end
        if not vim.tbl_contains(project_files, LEGACY_PROJECT_FILE) then
            local legacy = vim.fs.joinpath(dirs[i], LEGACY_PROJECT_FILE)
            local st = vim.uv.fs_stat(legacy)
            if st and st.type == "file" then
                table.insert(out, legacy)
            end
        end
    end
    return out
end

--- The nearest project file for *start_dir* (the one a save updates).
--- Returns the directory containing it and its path, or nil.
--- @param start_dir? string Defaults to vim.fn.getcwd().
--- @return string|nil root_dir
--- @return string|nil file_path
function M.find_root(start_dir)
    local files = M.find_files(start_dir)
    local file = files[#files]
    if not file then
        return nil, nil
    end
    -- In the nearest folder, a current-name file wins over the retired one
    -- (a save must not go to the legacy file, whose format drops new keys).
    local dir = vim.fs.dirname(file)
    for i = #files, 1, -1 do
        if vim.fs.dirname(files[i]) ~= dir then
            break
        end
        if not is_legacy(files[i]) then
            file = files[i]
            break
        end
    end
    return dir, file
end

--- Read and parse the project file at *file_path*.
--- Returns the parsed table on success, or (nil, error_string) on any failure.
--- @param file_path string
--- @return table|nil
--- @return string|nil error
local function read_and_parse(file_path)
    local fd = io.open(file_path, "r")
    if not fd then
        return nil, "could not open " .. file_path
    end
    local content = fd:read("*a")
    fd:close()
    if not content or content == "" then
        return nil, file_path .. " is empty"
    end

    local ok, decoded = pcall(vim.json.decode, content)
    if not ok then
        return nil, "invalid JSON in " .. file_path .. ": " .. tostring(decoded)
    end
    if type(decoded) ~= "table" then
        return nil, file_path .. " must contain a JSON object at the top level"
    end
    return decoded, nil
end

--- Validate a legacy ``.mcp-companion.json`` against its schema.
--- Returns the validated config or (nil, error).  Unknown server names are
--- *not* checked here — that's done at apply time against the live server list.
--- @param raw table
--- @return table|nil config
--- @return string|nil error
local function validate_legacy(raw)
    local allowed = raw.allowed_servers
    local disabled = raw.disabled_servers

    if allowed ~= nil and disabled ~= nil then
        return nil, "allowed_servers and disabled_servers are mutually exclusive"
    end

    local function check_string_list(value, field)
        if type(value) ~= "table" then
            return field .. " must be an array of strings"
        end
        for i, v in ipairs(value) do
            if type(v) ~= "string" or v == "" then
                return field .. "[" .. i .. "] must be a non-empty string"
            end
        end
        return nil
    end

    if allowed ~= nil then
        local err = check_string_list(allowed, "allowed_servers")
        if err then
            return nil, err
        end
    end
    if disabled ~= nil then
        local err = check_string_list(disabled, "disabled_servers")
        if err then
            return nil, err
        end
    end

    local tool_system_prompts = raw.tool_system_prompts
    if tool_system_prompts ~= nil and type(tool_system_prompts) ~= "boolean" then
        return nil, "tool_system_prompts must be a boolean"
    end

    -- auto_approve: object mapping server name -> spec (boolean | string[]).
    local auto_approve = raw.auto_approve
    if auto_approve ~= nil then
        if type(auto_approve) ~= "table" or vim.islist(auto_approve) then
            return nil, "auto_approve must be an object mapping server names to specs"
        end
        for server_name, spec in pairs(auto_approve) do
            if type(server_name) ~= "string" or server_name == "" then
                return nil, "auto_approve keys must be non-empty server names"
            end
            if type(spec) ~= "boolean" then
                local err = check_string_list(spec, "auto_approve." .. server_name)
                if err then
                    return nil, err
                end
            end
        end
    end

    local adapters = raw.adapters
    local validated_adapters = nil
    if adapters ~= nil then
        if type(adapters) ~= "table" then
            return nil, "adapters must be an object"
        end
        validated_adapters = {}
        for adapter_name, acfg in pairs(adapters) do
            if type(adapter_name) ~= "string" or adapter_name == "" then
                return nil, "adapters keys must be non-empty strings"
            end
            if type(acfg) ~= "table" then
                return nil, "adapters." .. adapter_name .. " must be an object"
            end
            local a_allowed = acfg.allowed_servers
            local a_disabled = acfg.disabled_servers
            if a_allowed ~= nil and a_disabled ~= nil then
                return nil,
                    "adapters." .. adapter_name .. ": allowed_servers and disabled_servers are mutually exclusive"
            end
            if a_allowed ~= nil then
                local err = check_string_list(a_allowed, "adapters." .. adapter_name .. ".allowed_servers")
                if err then
                    return nil, err
                end
            end
            if a_disabled ~= nil then
                local err = check_string_list(a_disabled, "adapters." .. adapter_name .. ".disabled_servers")
                if err then
                    return nil, err
                end
            end
            validated_adapters[adapter_name] = {
                allowed_servers = a_allowed,
                disabled_servers = a_disabled,
            }
        end
    end

    return {
        allowed_servers = allowed,
        disabled_servers = disabled,
        tool_system_prompts = tool_system_prompts,
        auto_approve = auto_approve,
        adapters = validated_adapters,
    },
        nil
end

local SAMPLING_MODES = { "no", "ask", "yes" } -- narrow -> wide

--- A layer's sampling value, strictly. One that can't be read fails CLOSED
--- ("no", with an error to report): an unreadable value must never widen.
--- @param v any
--- @return table sampling {mode, context}
--- @return string|nil error
local function parse_sampling(v)
    local raw = type(v) == "string" and { mode = v } or v
    local context = type(raw) == "table" and raw.context
    if context == nil then
        context = false
    end
    if type(raw) ~= "table" or not vim.tbl_contains(SAMPLING_MODES, raw.mode) or type(context) ~= "boolean" then
        return { mode = "no", context = false },
            'sampling must be "yes", "ask", "no" or {mode, context}; treated as "no"'
    end
    return { mode = raw.mode, context = context }, nil
end

--- @param a table|nil
--- @param b table|nil
--- @return table|nil
local function narrow_sampling(a, b)
    if not a then
        return b
    end
    if not b then
        return a
    end
    local function rank(m)
        for i, x in ipairs(SAMPLING_MODES) do
            if x == m then
                return i
            end
        end
        return 1
    end
    local mode = rank(a.mode) <= rank(b.mode) and a.mode or b.mode
    return { mode = mode, context = a.context and b.context }
end

--- Validate one layer of a ``.mcp-combiner.json`` (top level, or a
--- ``clients.<name>`` section) into the internal shape. Key by key: a bad key
--- is reported and skipped, the rest of the layer still applies (a bad
--- sampling value fails closed instead).
--- @param raw table
--- @param where string
--- @param allow_clients boolean
--- @return table config
local function validate_new(raw, where, allow_clients)
    local cfg = {}
    local function warn(msg)
        log.warn("project config (%s): %s", where, msg)
    end
    local servers = raw.servers
    if type(servers) ~= "table" or vim.islist(servers) and next(servers) ~= nil then
        servers = raw.mcpServers
    end
    if servers ~= nil and (type(servers) ~= "table" or (vim.islist(servers) and next(servers) ~= nil)) then
        warn("servers must be an object of server name -> settings; ignored")
        servers = nil
    end
    if servers ~= nil then
        local disabled = {}
        for name, entry in pairs(servers) do
            if type(entry) == "table" then
                if entry.disabled == true then
                    table.insert(disabled, name)
                end
                if entry.command ~= nil or entry.url ~= nil then
                    warn(
                        "server '"
                            .. name
                            .. "' is a full definition; extra upstreams per project aren't supported yet (ignored)"
                    )
                end
            end
        end
        table.sort(disabled)
        if #disabled > 0 then
            cfg.disabled_servers = disabled
        end
    end
    if raw.onlyServers ~= nil then
        local ok = type(raw.onlyServers) == "table"
        if ok then
            for _, v in ipairs(raw.onlyServers) do
                if type(v) ~= "string" or v == "" then
                    ok = false
                end
            end
        end
        if ok then
            cfg.allowed_servers = raw.onlyServers
        else
            warn("onlyServers must be a list of server names; ignored")
        end
    end
    if raw.sampling ~= nil or raw.sampling == vim.NIL then
        local sampling, serr = parse_sampling(raw.sampling)
        if serr then
            warn(serr)
        end
        cfg.sampling = sampling
    end
    -- The Neovim-only keys, validated one at a time as in the legacy file.
    for _, key in ipairs({ "tool_system_prompts", "auto_approve" }) do
        if raw[key] ~= nil then
            local part, lerr = validate_legacy({ [key] = raw[key] })
            if part then
                cfg[key] = part[key]
            else
                warn(lerr .. "; ignored")
            end
        end
    end
    if allow_clients and raw.clients ~= nil then
        if type(raw.clients) ~= "table" or vim.islist(raw.clients) then
            warn("clients must be an object; ignored")
        else
            cfg.adapters = {}
            for name, section in pairs(raw.clients) do
                if type(section) == "table" then
                    cfg.adapters[name] = validate_new(section, where .. " clients." .. name, false)
                else
                    warn("clients." .. tostring(name) .. " must be an object; ignored")
                end
            end
        end
    end
    return cfg
end

--- Merge *layer* onto *base* (inner over outer): disables add up, an allow
--- list replaces, sampling narrows, the Neovim keys take the inner value.
--- @param base table|nil
--- @param layer table
--- @return table
local function merge(base, layer)
    if not base then
        return layer
    end
    local out = vim.deepcopy(base)
    if layer.disabled_servers then
        local seen, list = {}, {}
        for _, n in ipairs(out.disabled_servers or {}) do
            seen[n] = true
            table.insert(list, n)
        end
        for _, n in ipairs(layer.disabled_servers) do
            if not seen[n] then
                seen[n] = true
                table.insert(list, n)
            end
        end
        out.disabled_servers = list
    end
    if layer.allowed_servers then
        out.allowed_servers = layer.allowed_servers
    end
    out.sampling = narrow_sampling(out.sampling, layer.sampling)
    if layer.tool_system_prompts ~= nil then
        out.tool_system_prompts = layer.tool_system_prompts
    end
    if layer.auto_approve then
        out.auto_approve = vim.tbl_extend("force", out.auto_approve or {}, layer.auto_approve)
    end
    if layer.adapters then
        out.adapters = out.adapters or {}
        for name, section in pairs(layer.adapters) do
            out.adapters[name] = merge(out.adapters[name], section)
        end
    end
    return out
end

--- Read one project file into the internal shape (nil + error on failure).
--- @param file string
--- @return table|nil
--- @return string|nil
function M.read_file(file)
    local raw, parse_err = read_and_parse(file)
    if not raw then
        return nil, parse_err
    end
    if is_legacy(file) then
        notice_legacy(file)
        return validate_legacy(raw)
    end
    return validate_new(raw, file, true), nil
end

--- Resolve the per-project auto-approve override for a server, if any.
--- Returns the spec (boolean | string[]) from ``.mcp-companion.json``'s
--- ``auto_approve.<server_name>``, or nil if no project file / no override.
--- @param server_name string
--- @param start_dir? string Defaults to vim.fn.getcwd().
--- @return boolean|string[]|nil
function M.resolve_auto_approve(server_name, start_dir)
    local cfg = M.resolve(start_dir)
    if cfg and cfg.auto_approve then
        return cfg.auto_approve[server_name]
    end
    return nil
end

--- Discover and load the project config, if any.
--- Returns the merged config table or nil if no project file is in scope.
--- Every file walked up from *start_dir* is merged, outermost first; with
--- *client* (an adapter / agent name), each file's ``clients.<client>``
--- section (legacy: ``adapters.<client>``) is applied right after that file's
--- top level, as the Pi and Python readers do. Unreadable files are logged
--- and skipped.
--- @param start_dir? string Defaults to vim.fn.getcwd().
--- @param client? string
--- @return table|nil config
--- @return string|nil root_dir
function M.resolve(start_dir, client)
    local files = M.find_files(start_dir)
    if #files == 0 then
        return nil, nil
    end
    local root = vim.fs.dirname(files[#files])
    local cfg
    for _, file in ipairs(files) do
        local layer, err = M.read_file(file)
        if layer then
            cfg = merge(cfg, layer)
            local section = client and layer.adapters and layer.adapters[client]
            if section then
                cfg = merge(cfg, section)
            end
        else
            log.warn("project config (%s): %s", file, err)
        end
    end
    return cfg, root
end

--- The project's sampling setting for *adapter_name* (its section narrows the
--- top level), or nil when no layer sets one.
--- @param start_dir? string
--- @param adapter_name? string
--- @return table|nil {mode, context}
function M.resolve_sampling(start_dir, adapter_name)
    local cfg = M.resolve(start_dir, adapter_name)
    return cfg and cfg.sampling or nil
end

--- Decide the per-session allowed-servers list.
--- Project file wins; otherwise fall back to ``auto_*_tools`` from cc config.
---
--- Resolution order (first match wins):
---   1. The project files walked up from *start_dir* (each file's top level,
---      then its ``clients.<adapter_name>`` section), merged outermost first.
---   2. ``auto_value`` — the (already adapter-resolved) global cc setting.
---
--- Returns one of:
---   * ``nil``       — no filter, expose all servers (the combiner's default).
---   * ``string[]``  — allow-list; only the named servers are visible.
---
--- The ``disabled_servers`` form in the project file is converted to an
--- allow-list against the supplied ``known_servers``.  Unknown names in either
--- form are dropped with a warning so a stale project file doesn't 400 the
--- combiner filter endpoint.
---
--- @param auto_value boolean|string[]|nil The cc.auto_*_tools config value (already adapter-resolved by caller).
--- @param known_servers? string[] All server names known to the combiner.
--- @param start_dir? string Defaults to vim.fn.getcwd().
--- @param adapter_name? string Adapter name to check for per-adapter project overrides.
--- @return string[]|nil allowed
function M.resolve_allowed(auto_value, known_servers, start_dir, adapter_name)
    -- Each file's adapter section layers after that file's top level.
    local project_cfg = M.resolve(start_dir, adapter_name)
    if project_cfg then
        return M._apply_project_to_allowed(project_cfg, known_servers)
    end

    if auto_value == false then
        return {}
    elseif type(auto_value) == "table" then
        return auto_value
    end
    -- auto_value == true (or nil) → no filter
    return nil
end

--- @param project_cfg table
--- @param known_servers? string[]
--- @return string[]|nil
function M._apply_project_to_allowed(project_cfg, known_servers)
    local known = {}
    if known_servers then
        for _, name in ipairs(known_servers) do
            known[name] = true
        end
    end

    local function keep_known(list, field)
        local out = {}
        local dropped = {}
        for _, name in ipairs(list) do
            if next(known) == nil or known[name] then
                table.insert(out, name)
            else
                table.insert(dropped, name)
            end
        end
        if #dropped > 0 then
            log.warn(
                "project config: %s contains unknown server(s): %s — dropping",
                field,
                table.concat(dropped, ", ")
            )
        end
        return out
    end

    if project_cfg.allowed_servers then
        -- Merged layers can carry both: allowed AND not disabled.
        local off = {}
        for _, name in ipairs(project_cfg.disabled_servers or {}) do
            off[name] = true
        end
        local out = {}
        for _, name in ipairs(keep_known(project_cfg.allowed_servers, "allowed_servers")) do
            if not off[name] then
                table.insert(out, name)
            end
        end
        return out
    end

    if project_cfg.disabled_servers then
        if next(known) == nil then
            -- Without a known-server list we can't invert disabled→allowed.
            -- Bail out and let the global default take effect.
            log.warn(
                "project config: disabled_servers requires the combiner to be ready; falling back to global default"
            )
            return nil
        end
        local disabled = {}
        for _, name in ipairs(keep_known(project_cfg.disabled_servers, "disabled_servers")) do
            disabled[name] = true
        end
        local out = {}
        for _, name in ipairs(known_servers) do
            if not disabled[name] then
                table.insert(out, name)
            end
        end
        return out
    end

    return nil
end

-- ---------------------------------------------------------------------------
-- Saving a project file from current session state.
-- ---------------------------------------------------------------------------

local SCHEMA_URL = "https://geohar.github.io/mcp-companion/project.schema.json"

--- Convert a disabled-servers value (list or set) to a sorted name list.
--- @param disabled string[]|table<string, boolean>
--- @return string[]
local function as_sorted_list(disabled)
    local out = {}
    if disabled[1] ~= nil then
        for _, v in ipairs(disabled) do
            table.insert(out, v)
        end
    else
        for k, v in pairs(disabled) do
            if v then
                table.insert(out, k)
            end
        end
    end
    table.sort(out)
    return out
end

--- Choose the payload shape to write.
--- @param disabled string[]|table<string,boolean> Currently-disabled servers.
--- @param known_servers string[] All servers known to the combiner (excluding _combiner).
--- @param format "shortest"|"allowed"|"disabled" Defaults to "shortest".
--- @return table payload Ready for JSON encoding.
function M.format_payload(disabled, known_servers, format)
    format = format or "shortest"
    local disabled_list = as_sorted_list(disabled)
    local disabled_set = {}
    for _, name in ipairs(disabled_list) do
        disabled_set[name] = true
    end

    local allowed_list = {}
    for _, name in ipairs(known_servers or {}) do
        if not disabled_set[name] then
            table.insert(allowed_list, name)
        end
    end
    table.sort(allowed_list)

    local pick
    if format == "allowed" then
        pick = "allowed"
    elseif format == "disabled" then
        pick = "disabled"
    else
        -- Shortest list wins.  Tie → allowed (matches the documented
        -- "default off, opt in per project" workflow).
        if #disabled_list < #allowed_list then
            pick = "disabled"
        else
            pick = "allowed"
        end
    end

    if pick == "allowed" then
        return { allowed_servers = allowed_list }
    end
    return { disabled_servers = disabled_list }
end

--- Render *payload* as a pretty-printed JSON document with the schema URL.
--- @param payload table { allowed_servers = ... } or { disabled_servers = ... }
--- @return string json
function M.encode(payload)
    local field, items
    if payload.allowed_servers ~= nil then
        field, items = "allowed_servers", payload.allowed_servers
    elseif payload.disabled_servers ~= nil then
        field, items = "disabled_servers", payload.disabled_servers
    else
        error("project.encode: payload missing allowed_servers/disabled_servers")
    end

    local lines = {
        "{",
        '    "$schema": ' .. vim.json.encode(SCHEMA_URL) .. ",",
    }
    if #items == 0 then
        table.insert(lines, "    " .. vim.json.encode(field) .. ": []")
    else
        table.insert(lines, "    " .. vim.json.encode(field) .. ": [")
        for i, name in ipairs(items) do
            local sep = (i < #items) and "," or ""
            table.insert(lines, "        " .. vim.json.encode(name) .. sep)
        end
        table.insert(lines, "    ]")
    end
    table.insert(lines, "}")
    return table.concat(lines, "\n") .. "\n"
end

--- Set a ``.mcp-combiner.json`` document's server keys from *payload*
--- (``{allowed_servers}`` or ``{disabled_servers}``), keeping everything else.
--- @param doc table
--- @param payload table
--- @return table doc
function M.apply_payload(doc, payload)
    doc.onlyServers = nil
    local servers = type(doc.servers) == "table" and not vim.islist(doc.servers) and doc.servers or {}
    for _, entry in pairs(servers) do
        if type(entry) == "table" then
            entry.disabled = nil
        end
    end
    if payload.allowed_servers then
        doc.onlyServers = payload.allowed_servers
    else
        for _, name in ipairs(payload.disabled_servers or {}) do
            servers[name] = type(servers[name]) == "table" and servers[name] or {}
            servers[name].disabled = true
        end
    end
    for name, entry in pairs(servers) do
        if type(entry) == "table" and next(entry) == nil then
            servers[name] = nil
        end
    end
    doc.servers = next(servers) and servers or nil
    return doc
end

--- Pretty JSON (4-space indent, keys sorted) for a project document.
--- @param value any
--- @param indent? string
--- @return string
function M.encode_doc(value, indent, as_object)
    indent = indent or ""
    local inner = indent .. "    "
    if as_object and type(value) == "table" and next(value) == nil then
        return "{}" -- an emptied document is an object, not []
    end
    if type(value) == "table" then
        -- vim.json.decode gives an empty object a marker metatable; any other
        -- empty table is an empty array (onlyServers = []).
        if getmetatable(value) ~= vim._empty_dict_mt and vim.islist(value) then
            if #value == 0 then
                return "[]"
            end
            local parts = {}
            for _, v in ipairs(value) do
                table.insert(parts, inner .. M.encode_doc(v, inner))
            end
            return "[\n" .. table.concat(parts, ",\n") .. "\n" .. indent .. "]"
        end
        local keys = vim.tbl_keys(value)
        if #keys == 0 then
            return "{}"
        end
        table.sort(keys, function(a, b)
            return tostring(a) < tostring(b)
        end)
        local parts = {}
        for _, k in ipairs(keys) do
            table.insert(parts, inner .. vim.json.encode(tostring(k)) .. ": " .. M.encode_doc(value[k], inner))
        end
        return "{\n" .. table.concat(parts, ",\n") .. "\n" .. indent .. "}"
    end
    return vim.json.encode(value)
end

--- Resolve the path the project file should be saved to.
--- The nearest existing project file walked up from *start_dir* wins so that
--- a save call updates the file the chat is already reading.  Otherwise
--- the file is created at *start_dir*/.mcp-combiner.json (the first of the
--- combiner's project file names).
--- @param start_dir? string Defaults to vim.fn.getcwd().
--- @return string path
function M.save_target_path(start_dir)
    start_dir = start_dir or vim.fn.getcwd()
    local _, file = M.find_root(start_dir)
    if file then
        return file
    end
    return vim.fs.joinpath(start_dir, project_files[1] or DEFAULT_PROJECT_FILE)
end

--- Resolve the effective ``tool_system_prompts`` value.
---
--- Priority order (project file > plugin config > built-in default):
---   1. ``.mcp-companion.json`` walked up from cwd, if it sets the field.
---   2. The ``global_value`` argument (``cfg.cc.tool_system_prompts``).
---   3. ``true`` (the built-in default).
---
--- Use this from anywhere that previously read ``cfg.cc.tool_system_prompts``.
---
--- @param global_value boolean|nil The cc.tool_system_prompts plugin setting.
--- @param start_dir? string Defaults to vim.fn.getcwd().
--- @return boolean
function M.resolve_tool_system_prompts(global_value, start_dir)
    local cfg = M.resolve(start_dir)
    if cfg and cfg.tool_system_prompts ~= nil then
        return cfg.tool_system_prompts
    end
    if global_value ~= nil then
        return global_value
    end
    return true
end

--- Compute the set of servers currently *hidden* by a project file.
---
--- ``allowed_servers``  → hidden = known_servers \ allowed
--- ``disabled_servers`` → hidden = the listed names
--- nil project_cfg      → hidden = empty (no file = all visible)
---
--- @param project_cfg table|nil Result of M.resolve(); nil if no file in scope.
--- @param known_servers string[]
--- @return table<string, boolean>
function M.project_disabled_set(project_cfg, known_servers)
    local out = {}
    if not project_cfg then
        return out
    end
    for _, name in ipairs(project_cfg.disabled_servers or {}) do
        out[name] = true
    end
    if project_cfg.allowed_servers then
        local allowed = {}
        for _, name in ipairs(project_cfg.allowed_servers) do
            allowed[name] = true
        end
        for _, name in ipairs(known_servers or {}) do
            if not allowed[name] then
                out[name] = true
            end
        end
    end
    return out
end

--- Toggle *server_name*'s presence in the project file.
---
--- Reads the current project file (if any), flips the server's visibility,
--- and writes back.  The output keeps the same shape as the existing file
--- (``allowed_servers`` or ``disabled_servers``); when no file exists yet, the
--- new file is rendered in the shortest form via ``format = "shortest"``.
---
--- @param server_name string
--- @param known_servers string[] All servers known to the combiner (without _combiner).
--- @param start_dir? string Defaults to vim.fn.getcwd().
--- @return table result {
---   action = "wrote"|"unchanged",
---   path = string,
---   payload = table,
---   was_visible = boolean,    -- visibility BEFORE the toggle
---   now_visible = boolean,    -- visibility AFTER the toggle
--- }
function M.toggle_in_project_file(server_name, known_servers, start_dir)
    assert(type(server_name) == "string" and server_name ~= "", "project.toggle_in_project_file: server_name required")

    -- Visibility from every layer; the edit goes to the nearest file only (its
    -- own layer), so an outer file's settings stay as they are.
    local merged = M.resolve(start_dir)
    local was_visible = not M.project_disabled_set(merged, known_servers)[server_name]
    local target = M.save_target_path(start_dir)
    local project_cfg = vim.uv.fs_stat(target) and M.read_file(target) or nil
    local disabled = M.project_disabled_set(project_cfg, known_servers)
    -- Visible now -> hide it; hidden now -> show it (in this file's layer).
    disabled[server_name] = was_visible or nil

    -- Preserve the existing file's shape. A new-format file defaults to a
    -- disable (it layers: an allow list would replace the outer files' lists);
    -- a legacy file is created in the shortest form, as before.
    local format = is_legacy(target) and "shortest" or "disabled"
    if project_cfg then
        if project_cfg.allowed_servers then
            format = "allowed"
        elseif project_cfg.disabled_servers then
            format = "disabled"
        end
    end

    local result = M.save({
        disabled = disabled,
        known_servers = known_servers,
        format = format,
        path = target,
        force = true,
    })
    result.was_visible = was_visible
    result.now_visible = not M.project_disabled_set(M.resolve(start_dir), known_servers)[server_name]
    return result
end

--- Persist *payload* to the project file.
---
--- Behaviour:
---   * File missing            → write, return action="wrote".
---   * File exists, same bytes → no-op,  return action="unchanged".
---   * File exists, different  → if opts.force → overwrite (action="wrote"),
---                               else action="would_overwrite" so the caller
---                               can prompt the user before retrying with
---                               force=true.
---
--- @param opts table {
---   disabled       = string[]|table<string,boolean>,
---   known_servers  = string[],
---   format         = "shortest"|"allowed"|"disabled" (default "shortest"),
---   path           = string (optional, override discovery),
---   force          = boolean (default false),
--- }
--- @return table result {
---   action = "wrote"|"unchanged"|"would_overwrite",
---   path = string,
---   payload = table,
---   existing = string|nil,
---   contents = string,
--- }
function M.save(opts)
    assert(type(opts) == "table", "project.save: opts table required")
    assert(opts.known_servers, "project.save: known_servers required")

    local payload = M.format_payload(opts.disabled or {}, opts.known_servers, opts.format)
    local path = opts.path or M.save_target_path()

    local fd = io.open(path, "r")
    local existing
    if fd then
        existing = fd:read("*a")
        fd:close()
    end
    local contents
    if is_legacy(path) then
        contents = M.encode(payload)
    else
        -- .mcp-combiner.json: change only the server keys, keep the rest
        -- (sampling, clients, the Neovim keys, extra fields).
        local doc = {}
        if existing and existing:match("%S") then
            local ok, decoded = pcall(vim.json.decode, existing)
            if not ok or type(decoded) ~= "table" or (vim.islist(decoded) and next(decoded) ~= nil) then
                -- Never overwrite a file we can't read: its other keys would be lost.
                return {
                    action = "refused",
                    path = path,
                    payload = payload,
                    existing = existing,
                    reason = path .. " isn't valid JSON (fix it first; it was not changed)",
                }
            end
            doc = decoded
        end
        contents = M.encode_doc(M.apply_payload(doc, payload), nil, true) .. "\n"
    end

    if existing == contents then
        return { action = "unchanged", path = path, payload = payload, contents = contents }
    end

    if existing ~= nil and not opts.force then
        return {
            action = "would_overwrite",
            path = path,
            payload = payload,
            existing = existing,
            contents = contents,
        }
    end

    local parent = vim.fs.dirname(path)
    if parent and parent ~= "" then
        vim.fn.mkdir(parent, "p")
    end

    local out = assert(io.open(path, "w"), "project.save: could not open " .. path .. " for writing")
    out:write(contents)
    out:close()

    return { action = "wrote", path = path, payload = payload, contents = contents }
end

return M
