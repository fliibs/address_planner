# Register parity injection

Treat the injection input as a held control level. A test controller must know which mode it selected. The output has no separate valid or done bit.

* The default `comparator_bist` checks both comparator inputs without corrupting storage. Use a stable test window with all participating clocks running, resets inactive and no writes. Wait for the level to reach **every** domain and then allow two more local rising edges for the two comparison results. Sample after those edges while the level remains high. With the built-in two-stage synchronizer this is nominally the fourth capturing edge in RTL. Allow for asynchronous sampling uncertainty in hardware. A high result then means all comparisons passed. An earlier high is not completion.
* During staggered entry or exit, only domains in normal mode contribute their real parity errors. A passing domain cannot by itself assert the mixed-mode output. Reset during a test invalidates that observation. Release the control, wait for all domains to see low and allow a local clearing edge before restarting.
* Select `parity_inject_mode="legacy"` explicitly for integrations that inject on a write. Hold the synchronized level high through the selected write. Idle assertion does not corrupt data. Wait for synchronized low before rewriting the protected field to repair it. This mode always reports normal parity errors.
* Synchronize an asynchronous source once in the receiving clock domain. Set `parity_inject_sync="2ff"` or supply a qualified `CdcSyncCellConfig` for internal synchronization. Use `"none"` only for an already synchronized or synchronous source. Legacy mode defaults to `"none"` for compatibility. Provide external cell RTL and timing constraints separately when using a custom cell.

Run `python3 -m unittest discover -s test/case -p test_regbank_parity_bist.py` in the configured project environment. Install Icarus Verilog for the held-level simulation.
