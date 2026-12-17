FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Generate the gRPC code from the .proto at build time (same as A2)
RUN python -m grpc_tools.protoc -I. --python_out=. --grpc_python_out=. booking.proto

ENV DB_PATH=/data/booking.db
VOLUME ["/data"]

# 8000 = HTTP (+ /metrics with both HTTP and gRPC metrics), 50051 = gRPC
EXPOSE 8000 50051

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]