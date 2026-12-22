# Northwind Sensor Network

The fictional network has three field stations (`north`, `east`, `south`) and
one relay hub. Each station samples temperature, wind speed and battery level
once every five minutes.

## Data flow

1. A station stores samples locally in a ring buffer.
2. Every fifteen minutes a station uploads its newest batch to the relay hub.
3. The hub validates timestamps and writes daily summaries to cold storage.

The relay hub keeps the last seven days of raw samples for inspection. Older
samples are available only as daily summaries.
