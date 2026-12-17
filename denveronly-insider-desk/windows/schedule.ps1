$ErrorActionPreference = 'Stop'
$action = New-ScheduledTaskAction -Execute $env:ComSpec -Argument ('/d /c ""' + $PSScriptRoot + '\nightly.cmd""') -WorkingDirectory $PSScriptRoot
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName InsiderLabNightly -Trigger (New-ScheduledTaskTrigger -Daily -At '03:00') -Action $action -Settings $settings -Description 'Optional local Insider Lab analysis' -Force
