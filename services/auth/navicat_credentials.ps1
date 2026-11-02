Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()
$dialog = New-Object System.Windows.Forms.Form
$dialog.Text = 'CodePulse 数据库连接信息'
$dialog.Size = New-Object System.Drawing.Size(490,350)
$dialog.StartPosition = 'CenterScreen'
$dialog.FormBorderStyle = 'FixedDialog'
$dialog.MaximizeBox = $false
$dialog.Font = New-Object System.Drawing.Font('Microsoft YaHei UI',10)
$description = New-Object System.Windows.Forms.Label
$description.Location = New-Object System.Drawing.Point(24,20)
$description.Size = New-Object System.Drawing.Size(425,45)
$description.Text = 'Navicat 新建 PostgreSQL 连接，使用以下本机只读账号。'
$dialog.Controls.Add($description)
$details = New-Object System.Windows.Forms.TextBox
$details.Location = New-Object System.Drawing.Point(24,75)
$details.Size = New-Object System.Drawing.Size(425,105)
$details.Multiline = $true
$details.ReadOnly = $true
$details.Text = "主机：127.0.0.1`r`n端口：$env:CODEPULSE_DB_PORT`r`n数据库：codepulse_auth`r`n用户名：codepulse_viewer"
$dialog.Controls.Add($details)
$password = New-Object System.Windows.Forms.TextBox
$password.Location = New-Object System.Drawing.Point(24,195)
$password.Size = New-Object System.Drawing.Size(425,28)
$password.ReadOnly = $true
$password.UseSystemPasswordChar = $true
$password.Text = $env:CODEPULSE_DB_PASSWORD
$dialog.Controls.Add($password)
$copy = New-Object System.Windows.Forms.Button
$copy.Location = New-Object System.Drawing.Point(24,245)
$copy.Size = New-Object System.Drawing.Size(130,35)
$copy.Text = '复制数据库密码'
$copy.Add_Click({ [System.Windows.Forms.Clipboard]::SetText($password.Text); $copy.Text = '已复制' })
$dialog.Controls.Add($copy)
$show = New-Object System.Windows.Forms.CheckBox
$show.Location = New-Object System.Drawing.Point(175,250)
$show.Size = New-Object System.Drawing.Size(140,30)
$show.Text = '显示密码'
$show.Add_CheckedChanged({ $password.UseSystemPasswordChar = -not $show.Checked })
$dialog.Controls.Add($show)
[void]$dialog.ShowDialog()
$password.Text = ''
Remove-Item Env:CODEPULSE_DB_PASSWORD -ErrorAction SilentlyContinue
