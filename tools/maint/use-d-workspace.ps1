$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).ProviderPath
if ([IO.Path]::GetPathRoot($projectRoot) -ne 'D:\') {
    throw "Project runtime must be on D: ($projectRoot)"
}

$runtimeRoot = Join-Path $projectRoot '.runtime'
New-Item -ItemType Directory -Force -Path $runtimeRoot | Out-Null
$runtimeItem = Get-Item -LiteralPath $runtimeRoot -Force
if ($runtimeItem.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw "Project runtime must be a real directory on D: ($runtimeRoot)"
}

$workspacePaths = @{
    TEMP = 'tmp'
    TMP = 'tmp'
    TMPDIR = 'tmp'
    UV_CACHE_DIR = 'cache/uv'
    UV_PYTHON_INSTALL_DIR = 'python'
    PIP_CACHE_DIR = 'cache/pip'
    npm_config_cache = 'cache/npm'
    npm_config_logs_dir = 'logs/npm'
    CONDA_PKGS_DIRS = 'cache/conda'
    CONDA_ENVS_PATH = 'envs/conda'
    XDG_CACHE_HOME = 'cache'
    HF_HOME = 'cache/models/huggingface'
    HF_HUB_CACHE = 'cache/models/huggingface/hub'
    DOCLING_CACHE_DIR = 'cache/models/docling'
    TORCH_HOME = 'cache/models/torch'
    CUDA_CACHE_PATH = 'cache/cuda'
    TRITON_CACHE_DIR = 'cache/triton'
    CXO_MODEL_CACHE = 'cache/models'
    CXO_RUN_LOG_DIR = 'logs'
}

foreach ($entry in $workspacePaths.GetEnumerator()) {
    $destination = $runtimeRoot
    foreach ($part in $entry.Value.Split('/')) {
        $destination = Join-Path $destination $part
        New-Item -ItemType Directory -Force -Path $destination | Out-Null
        $item = Get-Item -LiteralPath $destination -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Runtime paths must be real directories on D: ($destination)"
        }
    }
    [Environment]::SetEnvironmentVariable($entry.Key, $destination, 'Process')
}
[Environment]::SetEnvironmentVariable('CXO_RUN_DIR', $runtimeRoot, 'Process')
[Environment]::SetEnvironmentVariable('HF_HUB_DISABLE_XET', '1', 'Process')
[Environment]::SetEnvironmentVariable('npm_config_logs_max', '0', 'Process')
