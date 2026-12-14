# Windows only. Dot-source with -Load in the process launching the API or worker.
param([switch]$Load)
. "$PSScriptRoot\use-d-workspace.ps1"
$keyFile = Join-Path $env:CXO_RUN_DIR 'deepseek.dpapi'
if ($Load) {
    if (-not $env:DEEPSEEK_API_KEY) {
        if (-not (Test-Path -LiteralPath $keyFile)) { throw 'Run deepseek-key.ps1 first.' }
        $secret = Get-Content -Raw -LiteralPath $keyFile | ConvertTo-SecureString -ErrorAction Stop
        try {
            $env:DEEPSEEK_API_KEY = [Net.NetworkCredential]::new('', $secret).Password
        } finally { $secret.Dispose() }
    }
    if ($env:DEEPSEEK_API_KEY -notmatch '^[!-~]+$') { throw 'Invalid API key format.' }
    $env:CXO_EXTERNAL_CREDENTIAL_CONFIGURED = '1'
    return
}

Add-Type -AssemblyName PresentationFramework
$window = [Windows.Markup.XamlReader]::Parse(@"
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
 Title="CXO | DeepSeek API Key" SizeToContent="WidthAndHeight" WindowStartupLocation="CenterScreen"
 ResizeMode="NoResize" Topmost="True">
 <StackPanel Margin="24" Width="420">
  <TextBlock Text="DeepSeek API Key" FontSize="18" FontWeight="Bold"/>
  <TextBlock Margin="0,10" TextWrapping="Wrap" Text="Save encrypted for this Windows user on D: (DPAPI). Used for real CXO model tests. API charges may apply."/>
  <PasswordBox Name="KeyInput" Padding="6" MaxLength="512"/>
  <TextBlock Name="Feedback" Margin="0,6" Foreground="Firebrick"/>
  <StackPanel Orientation="Horizontal" HorizontalAlignment="Right">
   <Button IsCancel="True" Padding="16,5" Margin="0,0,8,0">Cancel</Button>
   <Button Name="SaveKey" IsDefault="True" Padding="16,5">Save key</Button>
  </StackPanel>
 </StackPanel>
</Window>
"@)
$box = $window.FindName('KeyInput')
$window.FindName('SaveKey').Add_Click({
    if ($box.Password -notmatch '^[!-~]{12,}$') {
        $window.FindName('Feedback').Text = 'Enter a valid API key without whitespace.'
        return
    }
    $window.DialogResult = $true
})
$window.Add_ContentRendered({ $box.Focus() | Out-Null })
if ($window.ShowDialog()) {
    $secret = $box.SecurePassword
    try {
        $encrypted = ConvertFrom-SecureString -SecureString $secret -ErrorAction Stop
        Set-Content -LiteralPath $keyFile -Value $encrypted -NoNewline -Encoding Ascii -ErrorAction Stop
        Write-Output 'DeepSeek key saved (Windows DPAPI).'
    } finally { $box.Clear(); $secret.Dispose() }
} else { Write-Output 'Cancelled.' }
