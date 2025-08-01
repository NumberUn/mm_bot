#!/usr/bin/env python3
"""
Test script to demonstrate the cleanup functionality
Run this script and press Ctrl+C to see the cleanup in action
"""

import time
import signal
import sys

def cleanup_handler(signum, frame):
    """Handle cleanup on signal"""
    print(f"\nReceived signal {signal.Signals(signum).name}")
    print("Performing cleanup...")
    print("1. Cancelling all orders")
    print("2. Closing database connections")
    print("3. Closing WebSocket connections")
    print("4. Sending shutdown notification")
    print("Cleanup completed!")
    sys.exit(0)

def main():
    # Register signal handlers
    signal.signal(signal.SIGINT, cleanup_handler)   # Ctrl+C
    signal.signal(signal.SIGTERM, cleanup_handler)  # Termination signal
    
    print("Bot started. Press Ctrl+C to test cleanup...")
    print("This will demonstrate:")
    print("- Signal handling")
    print("- Order cancellation")
    print("- Database cleanup")
    print("- WebSocket closure")
    print("- Telegram notification")
    
    try:
        while True:
            print("Bot running... (Ctrl+C to exit)")
            time.sleep(5)
    except KeyboardInterrupt:
        print("\nKeyboard interrupt received")
        cleanup_handler(signal.SIGINT, None)

if __name__ == "__main__":
    main() 