# Plain base image, NOT the -ml / CUDA variant. This app only moves bytes
# around, so there is no reason to pull ~25 GB of CUDA layers onto the node.
FROM waggle/plugin-base:1.1.1-base

COPY requirements.txt /app/
RUN pip3 install --no-cache-dir --upgrade -r /app/requirements.txt

COPY . /app/
WORKDIR /app
ENTRYPOINT ["python3", "/app/main.py"]
