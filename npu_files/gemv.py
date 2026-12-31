"""Build the AIE2P tiled dot-product design for quantized RNNoise layers."""
import numpy as np
from aie.iron import Kernel, ObjectFifo, Program, Runtime, Worker
from aie.iron.controlflow import range_
from aie.iron.device import NPU2Col1

COLUMNS = 384
ROWS_PER_TILE = 16
TILES = 72

def main():
    vector_type = np.ndarray[(COLUMNS,), np.dtype[np.int8]]
    weight_type = np.ndarray[(ROWS_PER_TILE * COLUMNS,), np.dtype[np.int8]]
    output_type = np.ndarray[(ROWS_PER_TILE,), np.dtype[np.int32]]
    all_weights = np.ndarray[(TILES * ROWS_PER_TILE * COLUMNS,), np.dtype[np.int8]]
    all_output = np.ndarray[(TILES * ROWS_PER_TILE,), np.dtype[np.int32]]
    vectors = ObjectFifo(vector_type, name="vectors")
    weights = ObjectFifo(weight_type, name="weights")
    outgoing = ObjectFifo(output_type, name="outgoing")
    dot = Kernel("rnnoise_dot", "gemv.o", [vector_type, weight_type, output_type])

    def process(receive, matrix, send, kernel):
        vector = receive.acquire(1)
        for _ in range_(TILES):
            tile = matrix.acquire(1)
            result = send.acquire(1)
            kernel(vector, tile, result)
            send.release(1)
            matrix.release(1)
        receive.release(1)

    worker = Worker(process, [vectors.cons(), weights.cons(), outgoing.prod(), dot])

    def transfer(vector, matrix, result, input_port, weight_port, output_port):
        input_port.fill(vector)
        weight_port.fill(matrix)
        output_port.drain(result, wait=True)

    runtime = Runtime(
        transfer, [vector_type, all_weights, all_output, vectors.prod(), weights.prod(), outgoing.cons()]
    )
    print(Program(NPU2Col1(), runtime, workers=[worker]).resolve_program())

if __name__ == "__main__":
    main()
