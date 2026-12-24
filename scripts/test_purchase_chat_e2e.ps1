#requires -Version 5.1
[CmdletBinding()]
param(
    [string]$AgentRepo = '',
    [string]$PytestArgs = ''
)

$ErrorActionPreference = 'Stop'
$gatewayRepo = Split-Path -Parent $PSScriptRoot
if (-not $AgentRepo) {
    $AgentRepo = Join-Path (Split-Path -Parent $gatewayRepo) 'Module AI - Agent'
}

$gwPython = Join-Path $gatewayRepo '.venv/Scripts/python.exe'
$agentPython = Join-Path $AgentRepo '.venv/Scripts/python.exe'

if (-not (Test-Path -LiteralPath $gwPython -PathType Leaf)) {
    Write-Error "Missing Auth_gateway venv interpreter: $gwPython"
    exit 1
}
if (-not (Test-Path -LiteralPath $agentPython -PathType Leaf)) {
    Write-Error "Missing Module AI - Agent venv interpreter: $agentPython"
    exit 1
}

$runner = @'
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

gw_repo = Path(sys.argv[1]).resolve()
agent_repo = Path(sys.argv[2]).resolve()
gw_python = Path(sys.argv[3]).resolve()
agent_python = Path(sys.argv[4]).resolve()
extra_args = sys.argv[5:]

ignore_files = shutil.ignore_patterns(
    ".env", ".env.*", "*.env", "*.pem", "*.key", "__pycache__", "*.pyc",
    ".agent_data", "data", "*.db", "*.db-*", "*.sqlite*", "*.log", ".venv", ".git",
)

with TemporaryDirectory(prefix="purchase-e2e-runner-") as sandbox:
    root = Path(sandbox)
    gw_copy = root / "gateway"
    gw_copy.mkdir()
    for d in ("alembic", "app", "scripts", "tests"):
        shutil.copytree(gw_repo / d, gw_copy / d, ignore=ignore_files)
    for f in ("alembic.ini", "pyproject.toml"):
        if (gw_repo / f).exists():
            shutil.copy2(gw_repo / f, gw_copy / f)

    temp = root / "tmp"
    temp.mkdir()
    env = {
        name: os.environ[name]
        for name in ("SystemRoot", "SystemDrive", "WINDIR", "ComSpec", "PATH", "PATHEXT",
                     "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS")
        if name in os.environ
    }
    env.update(
        TEMP=str(temp),
        TMP=str(temp),
        HOME=sandbox,
        USERPROFILE=sandbox,
        E2E_GATEWAY_REPO=str(gw_repo),
        E2E_AGENT_REPO=str(agent_repo),
        E2E_GATEWAY_PYTHON=str(gw_python),
        E2E_AGENT_PYTHON=str(agent_python),
    )

    cmd = [
        str(gw_python), "-I", "-B", "-X", "utf8", "-m", "pytest",
        "-v", "--tb=short",
        "tests/integration/test_purchase_chat_approval_e2e.py",
        *extra_args,
    ]
    result = subprocess.run(cmd, cwd=gw_copy, env=env, check=False)
sys.exit(result.returncode)
'@

$extra = @()
if ($PytestArgs) {
    $extra = $PytestArgs -split '\s+'
}
$runner | & $gwPython -I -B -X utf8 - $gatewayRepo $AgentRepo $gwPython $agentPython @extra
exit $LASTEXITCODE
