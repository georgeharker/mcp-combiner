--- The shared project-file cases (tests/fixtures/project-files.json), run
--- against the Neovim reader. The combiner (Python) and Pi (TypeScript)
--- suites run the same file, so the three readers can't drift apart.
---
---   nvim --headless -u NONE -c "luafile tests/test_project_shared.lua" -c "q"

local function script_dir()
    local info = debug.getinfo(1, "S")
    local src = info.source:sub(1, 1) == "@" and info.source:sub(2) or info.source
    return vim.fn.fnamemodify(src, ":p:h")
end
local repo_root = vim.fn.fnamemodify(script_dir(), ":h")
package.path = repo_root .. "/lua/?.lua;" .. repo_root .. "/lua/?/init.lua;" .. package.path
package.loaded["mcp_companion.log"] = {
    debug = function() end,
    info = function() end,
    warn = function() end,
    error = function() end,
}

local project = require("mcp_companion.project")
local fixture = table.concat(vim.fn.readfile(repo_root .. "/tests/fixtures/project-files.json"), "\n")
local cases = vim.json.decode(fixture).cases

local passed, failed = 0, 0

local function sorted(list)
    local out = vim.deepcopy(list or {})
    table.sort(out)
    return out
end

local function build(root, files)
    for rel, content in pairs(files) do
        local path = root .. "/" .. rel
        if type(content) == "table" and content["$dir"] then
            vim.fn.mkdir(path, "p")
        else
            vim.fn.mkdir(vim.fn.fnamemodify(path, ":h"), "p")
            local text = type(content) == "string" and content or vim.json.encode(content)
            local fd = assert(io.open(path, "w"))
            fd:write(text)
            fd:close()
        end
    end
end

print("=== shared project-file cases ===")
for _, case in ipairs(cases) do
    local root = vim.fn.resolve(vim.fn.tempname())
    vim.fn.mkdir(root, "p")
    local ok, err = pcall(function()
        build(root, case.files)
        local start = root .. "/" .. case.start
        vim.fn.mkdir(start, "p")
        local cfg = project.resolve(start, case.client) or {}
        local want = case.expect
        local got_disable = vim.json.encode(sorted(cfg.disabled_servers))
        assert(got_disable == vim.json.encode(sorted(want.disable)), "disable: " .. got_disable)
        local want_only = want.only ~= vim.NIL and want.only or nil
        local got_only = cfg.allowed_servers
        assert(
            vim.json.encode(got_only or vim.NIL) == vim.json.encode(want_only or vim.NIL),
            "only: " .. vim.json.encode(got_only or vim.NIL)
        )
        local want_s = want.sampling ~= vim.NIL and want.sampling or nil
        local got_s = cfg.sampling
        assert(
            (got_s == nil and want_s == nil)
                or (got_s and want_s and got_s.mode == want_s.mode and got_s.context == want_s.context),
            "sampling: " .. vim.inspect(got_s)
        )
    end)
    vim.fn.delete(root, "rf")
    if ok then
        passed = passed + 1
        print("  PASS: " .. case.name)
    else
        failed = failed + 1
        print("  FAIL: " .. case.name .. " — " .. tostring(err))
    end
end

print(string.format("\n=== %d passed, %d failed ===", passed, failed))
if failed > 0 then
    os.exit(1)
end
