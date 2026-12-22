from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any


class NodeWorkerRequestError(RuntimeError):
    pass


class NodeWorkerInitializationError(RuntimeError):
    pass


class NodeWorkerTransportError(RuntimeError):
    pass


class NodeAlgorithmWorker:
    MAX_BATCH_SIZE = 32
    PARALLEL_WORKER_COUNT = 2
    DEFAULT_PARALLEL_BATCH_CHARACTER_LIMIT = 8 * 1024 * 1024
    RETRYABLE_PARALLEL_OPERATIONS = frozenset({"classify", "difficulty"})

    def __init__(self) -> None:
        self.worker_path = Path(__file__).resolve().parents[2] / "node_worker" / "worker.mjs"
        default_modules = Path(__file__).resolve().parents[1] / "modules"
        self.modules_root = Path(
            os.environ.get("MALODY_METRICS_MODULES_ROOT", default_modules)
        ).expanduser()
        default_source = (
            Path(__file__).resolve().parents[2]
            / "vendor"
            / "nonebot_plugin_rework"
        )
        self.source_root = Path(os.environ.get("MALODY_REWORK_ROOT", str(default_source))).expanduser()
        self.node_executable = os.environ.get("MALODY_METRICS_NODE", "node")
        self._process: subprocess.Popen[str] | None = None
        self._parallel_processes: list[subprocess.Popen[str] | None] = [
            None for _ in range(self.PARALLEL_WORKER_COUNT - 1)
        ]
        self._source_fingerprint: str | None = None
        self._custom_module_fingerprints: dict[str, str] = {}
        self._lock = threading.Lock()
        self._parallel_batch_lock = threading.RLock()
        self._parallel_executor: ThreadPoolExecutor | None = None
        self.parallel_batch_character_limit = max(
            0,
            int(os.environ.get(
                "MALODY_METRICS_NODE_PARALLEL_BATCH_CHARACTER_LIMIT",
                str(self.DEFAULT_PARALLEL_BATCH_CHARACTER_LIMIT),
            )),
        )
        try:
            self.request_timeout_seconds = max(
                1.0,
                float(os.environ.get("MALODY_METRICS_NODE_TIMEOUT", "180")),
            )
        except ValueError:
            self.request_timeout_seconds = 180.0

    def ensure_source_fingerprint(self, fingerprint: str) -> None:
        with self._parallel_batch_lock:
            with self._lock:
                if fingerprint == self._source_fingerprint:
                    return
                self._stop_all_locked()
                self._source_fingerprint = fingerprint

    def _ensure_process(self, require_algorithm_source: bool = True) -> subprocess.Popen[str]:
        if self._process is None or self._process.poll() is not None:
            self._stop_main_locked()
            self._process = self._start_process(require_algorithm_source)
        return self._process

    def _ensure_parallel_process(
        self,
        worker_index: int,
        require_algorithm_source: bool,
    ) -> subprocess.Popen[str]:
        process_slot = worker_index - 1
        process = self._parallel_processes[process_slot]
        if process is None or process.poll() is not None:
            if process is not None:
                self._close_process(process)
            process = self._start_process(require_algorithm_source)
            self._parallel_processes[process_slot] = process
        return process

    def _start_process(self, require_algorithm_source: bool) -> subprocess.Popen[str]:
        if not self.worker_path.is_file():
            raise RuntimeError(f"Node worker was not found: {self.worker_path}")
        if require_algorithm_source and not self.source_root.is_dir():
            raise RuntimeError(f"Algorithm source directory was not found: {self.source_root}")
        environment = os.environ.copy()
        environment["MALODY_REWORK_ROOT"] = str(self.source_root)
        environment["MALODY_METRICS_MODULES_ROOT"] = str(self.modules_root)
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.Popen(
            [self.node_executable, str(self.worker_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            encoding="utf-8",
            bufsize=-1,
            env=environment,
            creationflags=creation_flags,
        )

    @staticmethod
    def _kill_if_running(process: subprocess.Popen[str]) -> None:
        try:
            if process.poll() is None:
                process.kill()
        except OSError:
            pass

    def request(
        self,
        operation: str,
        osu_text: str = "",
        options: dict[str, Any] | None = None,
    ) -> Any:
        request_id = uuid.uuid4().hex
        request: dict[str, Any] = {
            "id": request_id,
            "op": operation,
            "options": options or {},
        }
        if operation != "customModule":
            request["osuText"] = osu_text
        try:
            with self._parallel_batch_lock, self._lock:
                process = self._ensure_process(require_algorithm_source=operation != "customModule")
                if process.stdin is None or process.stdout is None:
                    raise NodeWorkerTransportError("Node worker streams are unavailable.")
                timeout = threading.Timer(
                    self.request_timeout_seconds,
                    self._kill_if_running,
                    args=(process,),
                )
                timeout.daemon = True
                timeout.start()
                try:
                    process.stdin.write(json.dumps(request, ensure_ascii=False, allow_nan=False) + "\n")
                    process.stdin.flush()
                    response_line = process.stdout.readline()
                finally:
                    timeout.cancel()
                if not response_line:
                    self._stop_main_locked()
                    raise NodeWorkerTransportError("Node worker exited before returning a response.")
                response = json.loads(response_line)
        except (OSError, ValueError) as error:
            raise NodeWorkerTransportError(f"Node worker communication failed: {error}") from error
        return self._response_result(response, request_id)

    def request_batch(
        self,
        requests: list[tuple[str, str, dict[str, Any] | None]],
    ) -> list[Any]:
        if len(requests) > self.MAX_BATCH_SIZE:
            raise ValueError(
                f"Node worker batches are limited to {self.MAX_BATCH_SIZE} requests."
            )
        if not requests:
            return []

        request_ids = [uuid.uuid4().hex for _ in requests]
        wire_requests: list[dict[str, Any]] = []
        for request_id, (operation, osu_text, options) in zip(request_ids, requests):
            wire_request: dict[str, Any] = {
                "id": request_id,
                "op": operation,
                "options": options or {},
            }
            if operation != "customModule":
                wire_request["osuText"] = osu_text
            wire_requests.append(wire_request)

        try:
            with self._parallel_batch_lock, self._lock:
                process = self._ensure_process(
                    require_algorithm_source=any(
                        operation != "customModule" for operation, _, _ in requests
                    )
                )
                if process.stdin is None or process.stdout is None:
                    raise NodeWorkerTransportError("Node worker streams are unavailable.")
                timeout = threading.Timer(
                    self.request_timeout_seconds,
                    self._kill_if_running,
                    args=(process,),
                )
                timeout.daemon = True
                timeout.start()
                try:
                    for request in wire_requests:
                        process.stdin.write(
                            json.dumps(request, ensure_ascii=False, allow_nan=False) + "\n"
                        )
                    process.stdin.flush()
                    response_lines = [process.stdout.readline() for _ in request_ids]
                finally:
                    timeout.cancel()
                if any(not response_line for response_line in response_lines):
                    self._stop_main_locked()
                    raise NodeWorkerTransportError(
                        "Node worker exited before returning all batch responses."
                    )
                responses = [json.loads(response_line) for response_line in response_lines]
        except (OSError, ValueError) as error:
            raise NodeWorkerTransportError(f"Node worker communication failed: {error}") from error

        for response, request_id in zip(responses, request_ids):
            if not isinstance(response, dict) or response.get("id") != request_id:
                raise NodeWorkerTransportError(
                    "Node worker response ID did not match its request."
                )
        return [
            self._response_result(response, request_id)
            for response, request_id in zip(responses, request_ids)
        ]

    def request_batch_parallel(
        self,
        requests: list[tuple[str, str, dict[str, Any] | None]],
    ) -> list[Any]:
        if len(requests) > self.MAX_BATCH_SIZE:
            raise ValueError(
                f"Node worker batches are limited to {self.MAX_BATCH_SIZE} requests."
            )
        if not requests:
            return []

        request_ids = [uuid.uuid4().hex for _ in requests]
        results: list[Any] = [None] * len(requests)
        batch: list[tuple[int, str, int, bool]] = []
        batch_bytes = 0
        with self._parallel_batch_lock:
            for request_index, (request_id, (operation, osu_text, options)) in enumerate(
                zip(request_ids, requests)
            ):
                encoded_request, request_bytes, oversized = self._encode_parallel_request(
                    request_id,
                    (operation, osu_text, options),
                )

                if oversized:
                    if batch:
                        partition_results = self._request_parallel_partition(
                            batch,
                            requests,
                            request_ids,
                        )
                        for item, result in zip(batch, partition_results):
                            results[item[0]] = result
                        batch = []
                        batch_bytes = 0
                    oversized_batch = [(request_index, encoded_request, request_bytes, True)]
                    partition_results = self._request_parallel_partition(
                        oversized_batch,
                        requests,
                        request_ids,
                    )
                    results[request_index] = partition_results[0]
                    continue

                if batch and batch_bytes + request_bytes > self.parallel_batch_character_limit:
                    partition_results = self._request_parallel_partition(
                        batch,
                        requests,
                        request_ids,
                    )
                    for item, result in zip(batch, partition_results):
                        results[item[0]] = result
                    batch = []
                    batch_bytes = 0

                batch.append((request_index, encoded_request, request_bytes, False))
                batch_bytes += request_bytes

            if batch:
                partition_results = self._request_parallel_partition(
                    batch,
                    requests,
                    request_ids,
                )
                for item, result in zip(batch, partition_results):
                    results[item[0]] = result
        return results

    def _encode_parallel_request(
        self,
        request_id: str,
        request: tuple[str, str, dict[str, Any] | None],
    ) -> tuple[str, int, bool]:
        operation, osu_text, options = request
        wire_request: dict[str, Any] = {
            "id": request_id,
            "op": operation,
            "options": options or {},
        }
        if operation != "customModule":
            wire_request["osuText"] = osu_text
        try:
            encoded_request = json.dumps(
                wire_request,
                ensure_ascii=False,
                allow_nan=False,
            ) + "\n"
        except (TypeError, ValueError) as error:
            raise NodeWorkerTransportError(
                f"Node worker communication failed: {error}"
            ) from error

        request_bytes = len(encoded_request.encode("utf-8"))
        oversized = request_bytes > self.parallel_batch_character_limit
        return encoded_request, request_bytes, oversized

    def _request_parallel_partition(
        self,
        partition: list[tuple[int, str, int, bool]],
        requests: list[tuple[str, str, dict[str, Any] | None]],
        request_ids: list[str],
    ) -> list[Any]:
        worker_batches: list[list[tuple[int, str, int, bool]]] = [
            [] for _ in range(self.PARALLEL_WORKER_COUNT)
        ]
        estimated_worker_load = [0] * self.PARALLEL_WORKER_COUNT
        for request in sorted(
            partition,
            key=lambda item: item[2],
            reverse=True,
        ):
            worker_index = min(
                range(self.PARALLEL_WORKER_COUNT),
                key=lambda index: estimated_worker_load[index],
            )
            worker_batches[worker_index].append(request)
            estimated_worker_load[worker_index] += request[2]
        for worker_batch in worker_batches:
            worker_batch.sort(key=lambda item: item[0])
        require_algorithm_source = any(
            requests[index][0] != "customModule" for index, _, _, _ in partition
        )

        if self._parallel_executor is None:
            self._parallel_executor = ThreadPoolExecutor(
                max_workers=self.PARALLEL_WORKER_COUNT,
                thread_name_prefix="node-algorithm",
            )
        futures: dict[int, Any] = {}
        errors: dict[int, Exception] = {}
        for worker_index, worker_batch in enumerate(worker_batches):
            if not worker_batch:
                continue
            try:
                with self._lock:
                    process = (
                        self._ensure_process(require_algorithm_source)
                        if worker_index == 0
                        else self._ensure_parallel_process(
                            worker_index,
                            require_algorithm_source,
                        )
                    )
                futures[worker_index] = self._parallel_executor.submit(
                    self._exchange_parallel_batch,
                    worker_index,
                    process,
                    [encoded_request for _, encoded_request, _, _ in worker_batch],
                    [request_ids[index] for index, _, _, _ in worker_batch],
                )
            except Exception as error:
                errors.update((index, error) for index, _, _, _ in worker_batch)

        results: dict[int, Any] = {}
        for worker_index, future in futures.items():
            worker_batch = worker_batches[worker_index]
            try:
                responses = future.result()
            except Exception as error:
                errors.update((index, error) for index, _, _, _ in worker_batch)
                continue
            for (request_index, _, _, _), response in zip(worker_batch, responses):
                try:
                    results[request_index] = self._response_result(
                        response, request_ids[request_index]
                    )
                except Exception as error:
                    errors[request_index] = error

        retryable_errors = (OSError, NodeWorkerTransportError, NodeWorkerInitializationError)
        for request_index in sorted(errors):
            error = errors[request_index]
            if not isinstance(error, retryable_errors):
                raise error
            if requests[request_index][0] not in self.RETRYABLE_PARALLEL_OPERATIONS:
                raise error
        retry_request_indices = sorted(errors)
        if retry_request_indices:
            retry_requests = [requests[index] for index in retry_request_indices]
            retry_results = self.request_batch(retry_requests)
            results.update(zip(retry_request_indices, retry_results))
        return [results[index] for index, _, _, _ in partition]

    def _exchange_parallel_batch(
        self,
        worker_index: int,
        process: subprocess.Popen[str],
        encoded_requests: list[str],
        request_ids: list[str],
    ) -> list[Any]:
        try:
            if process.stdin is None or process.stdout is None:
                raise NodeWorkerTransportError("Node worker streams are unavailable.")
            timeout = threading.Timer(
                self.request_timeout_seconds,
                self._kill_if_running,
                args=(process,),
            )
            timeout.daemon = True
            timeout.start()
            try:
                for request in encoded_requests:
                    process.stdin.write(request)
                process.stdin.flush()
                response_lines = [process.stdout.readline() for _ in request_ids]
            finally:
                timeout.cancel()
            if any(not response_line for response_line in response_lines):
                raise NodeWorkerTransportError(
                    "Node worker exited before returning all batch responses."
                )
            responses = [json.loads(response_line) for response_line in response_lines]
        except (OSError, ValueError) as error:
            self._discard_parallel_process(worker_index, process)
            raise NodeWorkerTransportError(
                f"Node worker communication failed: {error}"
            ) from error
        except NodeWorkerTransportError:
            self._discard_parallel_process(worker_index, process)
            raise

        if any(
            not isinstance(response, dict) or response.get("id") != request_id
            for response, request_id in zip(responses, request_ids)
        ):
            self._discard_parallel_process(worker_index, process)
            raise NodeWorkerTransportError(
                "Node worker response ID did not match its request."
            )
        return responses

    def _discard_parallel_process(
        self,
        worker_index: int,
        process: subprocess.Popen[str],
    ) -> None:
        with self._lock:
            if worker_index == 0:
                if self._process is process:
                    self._process = None
                    self._close_process(process)
            else:
                process_slot = worker_index - 1
                if self._parallel_processes[process_slot] is process:
                    self._parallel_processes[process_slot] = None
                    self._close_process(process)

    @staticmethod
    def _response_result(response: Any, request_id: str) -> Any:
        if not isinstance(response, dict) or response.get("id") != request_id:
            raise NodeWorkerTransportError("Node worker response ID did not match its request.")
        if response.get("ok") is not True:
            message = str(response.get("error") or "Node worker request failed.")
            if response.get("error_kind") == "worker":
                raise NodeWorkerInitializationError(message)
            raise NodeWorkerRequestError(message)
        return response.get("result")

    def request_custom_module(
        self,
        entrypoint: str,
        payload: dict[str, Any],
        module_fingerprint: str,
    ) -> Any:
        resolved_entrypoint = str(Path(entrypoint).resolve())
        with self._parallel_batch_lock:
            with self._lock:
                previous_fingerprint = self._custom_module_fingerprints.get(resolved_entrypoint)
                if previous_fingerprint is not None and previous_fingerprint != module_fingerprint:
                    self._stop_all_locked()
                self._custom_module_fingerprints[resolved_entrypoint] = module_fingerprint
        return self.request(
            "customModule",
            options={
                "modulePath": resolved_entrypoint,
                "moduleFingerprint": module_fingerprint,
                "payload": payload,
            },
        )

    def stop(self) -> None:
        with self._parallel_batch_lock:
            executor = self._parallel_executor
            self._parallel_executor = None
            with self._lock:
                self._stop_all_locked()
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)

    def _stop_main_locked(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        self._close_process(process)

    def _stop_all_locked(self) -> None:
        self._stop_main_locked()
        for worker_index, process in enumerate(self._parallel_processes):
            self._parallel_processes[worker_index] = None
            if process is not None:
                self._close_process(process)

    @staticmethod
    def _close_process(process: subprocess.Popen[str]) -> None:
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        if process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass
        if process.stderr is not None:
            try:
                process.stderr.close()
            except OSError:
                pass
