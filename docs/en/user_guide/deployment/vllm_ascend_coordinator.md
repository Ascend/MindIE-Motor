# Enabling Coordinator in the vLLM Ascend Image

If the vLLM Ascend image already has `mindie-motor-coord` preinstalled, you can start Coordinator with a single command and register existing Prefill (P) and Decode (D) instances. Clients send requests to Coordinator's inference port.

You can also install the standalone package in the image with `python3 -m pip install mindie-motor-coord`. The standalone package provides `python3 -m coord`, and the full Motor package provides `python3 -m motor.coord`. Both can be installed in the same Python environment.

## Preparing Inference Instances

First start the P and D instances that serve the same model, and confirm that the container running Coordinator can access each instance's HTTP inference port. If you deploy by following the community tutorial, you can proceed to the next step after the P and D engines are started, skipping the Proxy startup command in the tutorial. [1P1D deployment example for vLLM Ascend](https://docs.vllm.ai/projects/ascend/en/v0.30.0/tutorials/models/DeepSeek-V4.1-Flash.html#52-1p1d-pd-disaggregated-deployment)

## Starting Coordinator

Run the following command in the container where Coordinator is preinstalled. The example has one P instance and one D instance; replace the addresses and ports with the values the engines actually listen on.

```bash
python3 -m coord --host 0.0.0.0 --port 8000 \
  --prefill '192.0.2.11:7100,7101,7102,7103' \
  --decode '192.0.2.21:7100,7101,7102,7103,7104,7105,7106,7107'
```

- `--host` and `--port` specify the inference entry point. When omitted, `0.0.0.0` and `8000` are used respectively. These two values follow the standalone startup command. In standalone startup, the management interface listens only on `127.0.0.1`.
- When using the Layerwise Connector, append `--dispatch-mode cdp`. Set `POD_IP` or `--host` to the Coordinator address that Decode can access, and ensure the callback ports of each worker are reachable. Ports are allocated consecutively starting from `worker_metaserver_base_port`, one per worker.
- Each `--prefill` or `--decode` specifies one instance. Multiple HTTP inference ports on the same host are separated by commas. When one instance spans multiple hosts, join the host addresses with semicolons and enclose the entire parameter value in quotes, for example `--prefill '192.0.2.11:7100,7101;192.0.2.12:7100,7101'`.
- To register a second instance of the same role, append another `--prefill` or `--decode` parameter.

Seeing `Coordinator ready with 2 registered instances` indicates that the two instances are registered and the inference entry point is ready. Keep this command running in the foreground. If the management process exits abnormally, the foreground command exits with a non-zero status. Re-run the original command to register the instances again.

## Sending Inference Requests

Open another terminal in the same container and send a request to Coordinator. Replace `dsv41` with the model name shown in `Selected model for registration` in the startup log.

```bash
curl -fsS http://127.0.0.1:8000/v1/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"dsv41","prompt":"The capital of France is","max_tokens":16}'
```

The generated text in `choices[0].text` in the response indicates that the request has completed inference through Coordinator. After testing, press Ctrl+C in the terminal where Coordinator was started to stop the service.
