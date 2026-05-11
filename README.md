# Wash Status Dashboard

A real-time fullscreen dashboard for lab technicians to monitor open wash test requests from Smartsheet.

## Overview

This application connects to Smartsheet's API to display the current queue of incomplete wash tests. The dashboard automatically refreshes every minute and highlights overdue requests (>90 minutes old) to help prioritize work.

## Features

- **Live Data Display**: Shows bag number, submitted time, requestor, and wash type
- **Auto-Refresh**: Updates every 60 seconds to keep data current
- **Visual Alerts**: Overdue items (>90 minutes) highlighted in gold
- **Fullscreen Mode**: Optimized for lab display monitors
- **Reliability**: Auto-restart mechanism if data becomes stale
- **Prevents Sleep**: Keeps display active during operation

## Requirements

### Python Dependencies
- Python 3.7+ (with `tkinter` included)
- No additional packages required (uses standard library only)

### System Requirements
- Windows OS (uses Windows API for display control)
- Network access to Smartsheet API
- Smartsheet API token with read access to wash test sheet

## Setup

1. Clone this repository
2. Create a `config.json` file in the same directory:
```json
{
  "api_token": "YOUR_SMARTSHEET_API_TOKEN"
}
```
3. Run the dashboard:
```bash
python wash_open_status_board_live_v20.py
```

## Configuration

The dashboard is configured to connect to the "2024 Wash Grid" Smartsheet (sheet ID: 8594546254368644). To modify the target sheet or column mappings, edit the `WASH_SHEET` dictionary in the Python file.

### Adjustable Parameters
- `AUTO_REFRESH_MS`: Refresh interval (default: 60 seconds)
- `OVERDUE_MINUTES`: Threshold for overdue highlighting (default: 90 minutes)
- `STALE_RESTART_MINUTES`: Auto-restart if no refresh (default: 30 minutes)

## Usage

### Keyboard Shortcuts
- **F11**: Toggle fullscreen mode
- **Escape**: Exit fullscreen mode
- Window close button or Alt+F4 to exit application

### Logs
Application logs are stored in `wash_open_status_board.log` with automatic rotation (2MB max, 3 backup files).

## Security Note

⚠️ **Important**: The `config.json` file contains sensitive API credentials. Do not commit this file to version control. Consider using environment variables or secure credential storage for production deployments.

## Troubleshooting

- **Dashboard not loading**: Check network connectivity and API token validity
- **Stale data**: Dashboard will automatically restart if no successful refresh occurs within 30 minutes
- **Display sleep**: The application prevents system sleep, but check power settings if issues persist

## License

Internal use only - Adidas Manufacturing
