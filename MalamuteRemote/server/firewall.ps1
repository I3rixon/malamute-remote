#Requires -RunAsAdministrator
# Lets phones on the home network reach the Malamute Remote server. Run once.
# Remove with: Get-NetFirewallRule -Group 'Malamute Remote' | Remove-NetFirewallRule
if (Get-NetFirewallRule -Group 'Malamute Remote' -ErrorAction SilentlyContinue) {
    'The rules already exist.'
} else {
$common = @{ Group = 'Malamute Remote'; Direction = 'Inbound'; Action = 'Allow'; Profile = 'Any'; RemoteAddress = 'LocalSubnet' }
New-NetFirewallRule @common -DisplayName 'Malamute Remote (TCP 8073)' -Protocol TCP -LocalPort 8073 | Out-Null
New-NetFirewallRule @common -DisplayName 'Malamute Remote discovery (UDP 8074)' -Protocol UDP -LocalPort 8074 | Out-Null
'Done: TCP 8073 and UDP 8074 are open for the local network only.'
}

# A blocking rule wins over an allowing one. Windows adds it when its pop-up is cancelled.
$blocked = Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True -ErrorAction SilentlyContinue |
    Where-Object { ($_ | Get-NetFirewallApplicationFilter).Program -match 'python' }
if ($blocked) {
    'WARNING: these rules block Python and must be disabled for the server to work:'
    $blocked | Select-Object DisplayName, Name, Profile | Format-Table -AutoSize
}
