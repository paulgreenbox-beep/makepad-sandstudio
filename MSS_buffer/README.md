# MSS_buffer

`MSS_buffer` defines the in-flight `writer-rich-text` transfer contract. It validates a bounded fragment, computes receipt metadata without returning document text, and checks the Writer paste reply against that metadata.

The source and target Writer processes retain their own private clipboards. The MSS router authenticates both owned App IDs and applies its existing Makepad Remote deadline, FIFO, and outcome rules around the transfer. This module holds no process handles, persistent buffer, or Windows Clipboard connection.
