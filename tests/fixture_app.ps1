# A tiny window for end-to-end tests: a button (AutomationId "clickMe") that increments a counter
# (AutomationId "counter"). Closes itself after 10 minutes.
Add-Type -AssemblyName System.Windows.Forms
$form = New-Object System.Windows.Forms.Form
$form.Text = "Wizlink MCP Test"
$form.Width = 320; $form.Height = 160
$button = New-Object System.Windows.Forms.Button
$button.Name = "clickMe"; $button.Text = "Kliknij"; $button.Left = 20; $button.Top = 20; $button.Width = 120
$label = New-Object System.Windows.Forms.Label
$label.Name = "counter"; $label.Text = "0"; $label.Left = 170; $label.Top = 25
$button.Add_Click({ $label.Text = [string]([int]$label.Text + 1) })
$form.Controls.Add($button); $form.Controls.Add($label)
$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 600000; $timer.Add_Tick({ $form.Close() }); $timer.Start()
[void]$form.ShowDialog()
