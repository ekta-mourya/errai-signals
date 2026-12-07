# Architecture notes from `ford_lincoln_base_pt.dbc`

The file defines 331 messages between 15 named ECUs.
1 message has no named sender and 181 have no declared cycle time; for those, Errai cannot say who sends them or how often they should arrive.

## ECUs

- **ABS_ESC** sends 24 messages (fastest every 10 ms) and reads 69, from ECM_Diesel, GWM, IPMA_ADAS, PCM, PCM_HEV, PSCM, TCCM, TCM_DSL, TSTR.
- **CMR_DSMC** sends 3 messages (fastest every 200 ms) and reads 19, from ABS_ESC, GWM, PCM_HEV, PSCM, TSTR.
- **ECM_Diesel** sends 9 messages (fastest every 20 ms) and reads 66, from ABS_ESC, GWM, IPMA_ADAS, PCM, PSCM, TCCM, TCM_DSL, TSTR, VDM.
- **GWM** sends 127 messages (fastest every 200 ms) and reads 156, from ABS_ESC, ECM_Diesel, IPMA_ADAS, PCM, PCM_HEV, PSCM, SOBDMC_HPCM_FD1, TCCM, TCM_DSL, TSTR, VDM.
- **IPMA** sends 0 messages and reads 1, from GWM.
- **IPMA_ADAS** sends 62 messages (fastest every 20 ms) and reads 91, from ABS_ESC, CMR_DSMC, GWM, PCM, PCM_HEV, PSCM, TCCM, TCM_DSL, TSTR.
- **PCM** sends 6 messages (fastest every 30 ms) and reads 66, from ABS_ESC, GWM, IPMA_ADAS, PSCM, TCCM, TSTR.
- **PCM_HEV** sends 36 messages (fastest every 10 ms) and reads 71, from ABS_ESC, GWM, IPMA_ADAS, PCM, PSCM, SOBDMC_HPCM_FD1, TCCM, TSTR.
- **PSCM** sends 7 messages (fastest every 10 ms) and reads 44, from ABS_ESC, GWM, IPMA_ADAS, PCM, PCM_HEV, TCM_DSL, TSTR.
- **SOBDMC_HPCM_FD1** sends 26 messages (fastest every 20 ms) and reads 55, from ABS_ESC, GWM, PCM, PCM_HEV, TCM_DSL, TSTR.
- **TCCM** sends 5 messages (fastest every 10 ms) and reads 31, from ABS_ESC, GWM, PCM, PCM_HEV, PSCM, TCM_DSL, TSTR.
- **TCM_DSL** sends 7 messages (fastest every 10 ms) and reads 36, from ABS_ESC, ECM_Diesel, GWM, IPMA_ADAS, PCM, PCM_HEV, PSCM, TCCM, TSTR.
- **TSTR** sends 15 messages and reads 25, from ABS_ESC, CMR_DSMC, ECM_Diesel, GWM, IPMA_ADAS, PCM_HEV, PSCM, SOBDMC_HPCM_FD1, TCCM, TCM_DSL, VDM.
- **VDM** sends 3 messages (fastest every 20 ms) and reads 31, from ABS_ESC, GWM, PCM_HEV, PSCM, TCCM, TCM_DSL, TSTR.
- **XXX** sends 0 messages and reads 1, from IPMA_ADAS.

## Which ECUs the most others depend on

- GWM: its messages are read by 13 other ECUs. If GWM goes quiet, each of them loses the signals it takes from GWM.
- ABS_ESC: its messages are read by 12 other ECUs. If ABS_ESC goes quiet, each of them loses the signals it takes from ABS_ESC.
- TSTR: its messages are read by 12 other ECUs. If TSTR goes quiet, each of them loses the signals it takes from TSTR.
- PSCM: its messages are read by 11 other ECUs. If PSCM goes quiet, each of them loses the signals it takes from PSCM.
- PCM_HEV: its messages are read by 10 other ECUs. If PCM_HEV goes quiet, each of them loses the signals it takes from PCM_HEV.
