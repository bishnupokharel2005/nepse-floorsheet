# upload.ps1 - uploads this folder to GitHub as bishnupokharel2005/nepse-floorsheet
# Run from a NORMAL (not administrator) PowerShell window:
#     powershell -ExecutionPolicy Bypass -File .\upload.ps1
# It always works inside the folder that contains this script.

$ErrorActionPreference = "Stop"

$User = "bishnupokharel2005"
$Repo = "nepse-floorsheet"
$Url  = "https://github.com/$User/$Repo.git"

function Step($msg) { Write-Host ""; Write-Host "==> $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host ""; Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

# 0. Work in the script's own folder, never in a system folder
Set-Location -LiteralPath $PSScriptRoot
$here = (Get-Location).Path
if ($here -like "$env:windir*" -or $here -like "$env:ProgramFiles*") {
    Fail "This folder ($here) is a system folder. Move the unzipped 'nepse-floorsheet' folder to e.g. C:\Users\$env:USERNAME\Documents and run the script again."
}
if (-not (Test-Path ".\collect.py") -or -not (Test-Path ".\.github\workflows\floorsheet.yml")) {
    Fail "collect.py or .github\workflows\floorsheet.yml not found here. Run this script from inside the unzipped nepse-floorsheet folder."
}
Write-Host "Folder: $here"

# 1. Git must be installed
Step "Checking Git"
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Fail "Git is not installed. Install it with:  winget install --id Git.Git -e   (or from https://git-scm.com/download/win), then open a NEW PowerShell window and run this script again."
}
git --version

# 2. Git identity
Step "Setting your Git identity"
$name  = (git config --global user.name)
$email = (git config --global user.email)
if (-not $name)  { $name = $User; git config --global user.name $name }
if (-not $email) {
    $email = Read-Host "Enter your GitHub email address (or press Enter to use the private GitHub no-reply address)"
    if (-not $email) { $email = "$User@users.noreply.github.com" }
    git config --global user.email $email
}
Write-Host "Committing as: $name <$email>"

# 3. Local repository + first commit
Step "Creating the local repository"
if (-not (Test-Path ".\.git")) { git init -b main | Out-Null }
git branch -M main
git add -A
git diff --cached --quiet
if ($LASTEXITCODE -ne 0) {
    git commit -m "Update NEPSE floorsheet collector" | Out-Null
    Write-Host "Committed."
} else {
    Write-Host "Nothing new to commit."
}

# 4. Create the GitHub repository and push
$haveGh = [bool](Get-Command gh -ErrorAction SilentlyContinue)
$ghReady = $false
if ($haveGh) {
    cmd /c "gh auth status >nul 2>&1"
    $ghReady = ($LASTEXITCODE -eq 0)
    if (-not $ghReady) {
        Step "Signing in to GitHub (a browser window will open)"
        gh auth login -h github.com -p https -w
        cmd /c "gh auth status >nul 2>&1"
        $ghReady = ($LASTEXITCODE -eq 0)
    }
}

$pushed = $false
$remotes = @(git remote)
if ($remotes -notcontains "origin") {
    if ($ghReady) {
        Step "Creating $User/$Repo on GitHub and pushing (public repository, free Actions)"
        gh repo create "$User/$Repo" --public --source . --remote origin --push
        if ($LASTEXITCODE -ne 0) { Fail "gh could not create/push the repository. If it already exists, delete it on GitHub or run:  git remote add origin $Url ; git push -u origin main" }
        $pushed = $true
    } else {
        Step "Create the empty repository in your browser"
        Write-Host "A GitHub page will open. Check the name is '$Repo', choose Public,"
        Write-Host "do NOT add a README / .gitignore / license, then click 'Create repository'."
        Start-Process "https://github.com/new?name=$Repo&visibility=public"
        Read-Host "When the repository is created, press Enter here to continue"
        git remote add origin $Url
    }
}

if (-not $pushed) {
    # If GitHub already has commits (for example the collector's own data commits), merge them first.
    cmd /c "git ls-remote --exit-code --heads origin main >nul 2>&1"
    if ($LASTEXITCODE -eq 0) {
        Step "Merging the collector's latest commits from GitHub"
        git pull --rebase origin main
        if ($LASTEXITCODE -ne 0) { Fail "Could not merge GitHub's changes. Run 'git status' and paste the output here." }
    }
    Step "Pushing to GitHub (sign in if a window appears)"
    git push -u origin main
    if ($LASTEXITCODE -ne 0) { Fail "Push failed. Make sure the repository $Url exists and is empty, and that you are signed in as $User." }
}

# 5. Done
Step "Uploaded"
Write-Host "Repository : https://github.com/$User/$Repo"
Write-Host "Actions    : https://github.com/$User/$Repo/actions"
Write-Host ""
Write-Host "The first run starts by itself within a minute. After that it checks every 15 minutes."
Start-Process "https://github.com/$User/$Repo/actions"
