#!/bin/bash
# Start the Gemini web wrapper
# Usage: ./start-gemini.sh [port]

PORT=${1:-8089}
echo "Starting Gemini web wrapper on port $PORT..."
cd /home/henry/APPS/Gemini
uvicorn main:app --host 0.0.0.0 --port $PORT
