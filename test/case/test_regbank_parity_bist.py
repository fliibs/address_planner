"""Tests for two-phase comparator parity BIST and configurable CDC sync cells."""

import ast
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import pyslang

from address_planner import (
    CdcSyncCellConfig,
    Field,
    ReadOnly,
    ReadWrite,
    Register,
    RegSpace,
)


rtl_module = importlib.import_module("address_planner.RegSpaceRTL")
cdc_module = importlib.import_module("address_planner.address_planner_rtl.CdcSync")


def elaborate_with_pyslang(*verilog_texts):
    comp = pyslang.Compilation()
    for text in verilog_texts:
        comp.addSyntaxTree(pyslang.SyntaxTree.fromText(text))
    diags = list(comp.getAllDiagnostics())
    if diags:
        engine = pyslang.DiagnosticEngine(comp.sourceManager)
        formatted = []
        for diag in diags:
            formatted.append(str(diag))
        raise AssertionError(f"pyslang diagnostics ({len(diags)}): {formatted}")


GENERIC_SYNC_STUB = """
module generic_cdc_sync_2ff #(
    parameter int VT_TYPE = 0,
    parameter int SYN_NUM = 2
) (
    input  D,
    input  SI,
    input  SE,
    input  CP,
    input  RSTN,
    output Q
);
    reg [SYN_NUM-1:0] pipe;
    always @(posedge CP or negedge RSTN) begin
        if (!RSTN) pipe <= {SYN_NUM{1'b0}};
        else pipe <= {pipe[SYN_NUM-2:0], (D & ~SE) | (SI & SE)};
    end
    assign Q = pipe[SYN_NUM-1] & (VT_TYPE == 0 ? 1'b1 : 1'b1);
endmodule
"""

NO_RST_SYNC_STUB = """
module generic_cdc_sync_norst #(
    parameter int STAGES = 2
) (
    input  din,
    input  clk,
    output dout
);
    reg [STAGES-1:0] pipe;
    always @(posedge clk) pipe <= {pipe[STAGES-2:0], din};
    assign dout = pipe[STAGES-1];
endmodule
"""


class RegbankParityBistTest(unittest.TestCase):
    def setUp(self):
        self.previous_dir = Path.cwd()
        self.temp_dir = tempfile.TemporaryDirectory(prefix="regbank_parity_bist_")
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(os.chdir, self.previous_dir)
        os.chdir(self.temp_dir.name)

    def _clean_env(self):
        return patch.dict(
            os.environ,
            {
                cdc_module.ENV_PARITY_INJECT_MODE: "",
                cdc_module.ENV_PARITY_INJECT_PORT: "",
                cdc_module.ENV_PARITY_INJECT_SYNC: "",
            },
        )

    def test_single_parity_register_default_2ff_across_interfaces(self):
        with self._clean_env():
            for interface in ("apb", "apb4", "vr"):
                with self.subTest(interface=interface):
                    bank = RegSpace(f"single_{interface}", 4096, software_interface=interface)
                    ctrl = Register("control", parity=True)
                    ctrl.add(Field("value", 32, sw_access=ReadWrite, hw_access=ReadOnly), 0)
                    bank.add(ctrl, 0x0)

                    comp = rtl_module.RegSpaceRTL(bank).u
                    rtl = "\n".join(comp.verilog_def)
                    io_names = {sig.name_before_component for sig in comp.io_list}

                    self.assertIn("parity_err_inject", io_names)
                    self.assertIn("parity_hw_check_err", io_names)
                    # Default behavioral 2-FF synchronizer
                    self.assertIn("parity_err_inject_sync_d0 <= parity_err_inject;", rtl)
                    self.assertIn("parity_err_inject_ff <= parity_err_inject_sync_d0;", rtl)
                    # Two-phase comparator BIST signals
                    self.assertIn("inject_en_d <= parity_err_inject_ff;", rtl)
                    self.assertIn("assign inject_en_0 = (parity_err_inject_ff & (~inject_en_d));", rtl)
                    self.assertIn("inject_en_1 <= inject_en_0;", rtl)
                    self.assertIn("if(control_parity_ena) control_parity_bit <= control_parity_update;", rtl)
                    self.assertNotIn("(~control_parity_update)", rtl)
                    self.assertIn("if(inject_en_0) control_injected_data_cmp_a = (~control_parity_check_bit);", rtl)
                    self.assertIn("if((parity_err_inject_ff & inject_en_1)) control_injected_data_cmp_b = (~control_parity_bit);", rtl)
                    self.assertIn("assign control_cmp_out_tmp = (control_injected_data_cmp_a ^ control_injected_data_cmp_b);", rtl)
                    self.assertIn("assign control_inject_cmp_out = (&control_cmp_out_tmp);", rtl)
                    self.assertIn("assign control_normal_cmp_out = (|control_cmp_out_tmp);", rtl)
                    self.assertIn("if(inject_en_0) control_cmp_out_0 <= control_inject_cmp_out;", rtl)
                    self.assertIn("if((parity_err_inject_ff & inject_en_1)) control_cmp_out_inject <= (control_cmp_out_0 & control_inject_cmp_out);", rtl)
                    self.assertIn("else if((~parity_err_inject_ff)) control_cmp_out_inject <= 1'b0;", rtl)
                    self.assertIn("if(parity_err_inject_ff) control_parity_check_err = control_cmp_out_inject;", rtl)

                    comp.run_lint()
                    elaborate_with_pyslang(rtl)

    def test_multiple_parity_registers_deduplicate_inject_pulse_and_and_or_aggregate(self):
        with self._clean_env():
            bank = RegSpace("multi_parity", 4096, software_interface="apb4")
            for idx, name in enumerate(("cfg_a", "cfg_b", "cfg_c")):
                reg = Register(name, parity=True)
                reg.add(Field("val", 16, sw_access=ReadWrite, hw_access=ReadOnly), 0)
                bank.add(reg, idx * 4)

            comp = rtl_module.RegSpaceRTL(bank).u
            rtl = "\n".join(comp.verilog_def)

            # Shared edge-pulse registers/wires must be declared exactly once.
            self.assertEqual(len(re.findall(r"^\s*reg\b.*\binject_en_d\s*;", rtl, re.MULTILINE)), 1)
            self.assertEqual(len(re.findall(r"^\s*wire\b.*\binject_en_0\s*;", rtl, re.MULTILINE)), 1)
            self.assertEqual(len(re.findall(r"^\s*reg\b.*\binject_en_1\s*;", rtl, re.MULTILINE)), 1)

            # Top-level aggregation uses AND under inject self-test and OR in normal mode.
            self.assertIn(
                "if(parity_err_inject_ff) parity_hw_check_err = "
                "(cfg_a_parity_check_err & cfg_b_parity_check_err & cfg_c_parity_check_err);",
                rtl,
            )
            self.assertIn(
                "else parity_hw_check_err = "
                "(cfg_a_parity_check_err | cfg_b_parity_check_err | cfg_c_parity_check_err);",
                rtl,
            )

            comp.run_lint()
            elaborate_with_pyslang(rtl)

    def test_readonly_constant_parity_register_does_not_fail(self):
        with self._clean_env():
            bank = RegSpace("ro_const_parity", 4096, software_interface="apb4")
            version = Register("version", parity=True)
            version.add(
                Field("id", 16, sw_access=ReadOnly, hw_access=ReadOnly, init_value=0xA55A),
                0,
            )
            bank.add(version, 0x0)

            comp = rtl_module.RegSpaceRTL(bank).u
            rtl = "\n".join(comp.verilog_def)

            # Constant register has no parity_ena, yet still builds inject_en_0/1 and BIST comparator.
            self.assertNotIn("version_parity_ena", rtl)
            self.assertIn("assign inject_en_0 = (parity_err_inject_ff & (~inject_en_d));", rtl)
            self.assertIn("assign version_cmp_out_tmp = (version_injected_data_cmp_a ^ version_injected_data_cmp_b);", rtl)
            self.assertIn("version_cmp_out_inject", rtl)

            comp.run_lint()
            elaborate_with_pyslang(rtl)

    def test_multi_reset_domains_single_parity_domain_keeps_unsuffixed_names(self):
        with self._clean_env():
            bank = RegSpace("multi_rst_one_parity", 4096, software_interface="apb4")
            r_a = Register("dom_a", parity=True, rst_domain="rst_a_n")
            r_a.add(Field("v", 8, sw_access=ReadWrite, hw_access=ReadOnly), 0)
            bank.add(r_a, 0x0)

            r_b = Register("dom_b", parity=False, rst_domain="rst_b_n")
            r_b.add(Field("v", 8, sw_access=ReadWrite, hw_access=ReadOnly), 0)
            bank.add(r_b, 0x4)

            comp = rtl_module.RegSpaceRTL(bank).u
            rtl = "\n".join(comp.verilog_def)

            self.assertIn("always @(posedge clk or negedge rst_a_n) begin\n\t    if(~rst_a_n) inject_en_d <= 1'b0;", rtl)
            self.assertNotIn("inject_en_d_rst_a_n", rtl)
            comp.run_lint()
            elaborate_with_pyslang(rtl)

    def test_multi_reset_domains_both_with_parity_isolate_sync_and_pulses(self):
        with self._clean_env():
            sync_cfg = CdcSyncCellConfig(
                module_name="generic_cdc_sync_2ff",
                parameters={"VT_TYPE": 0, "SYN_NUM": 2},
                ports={"data": "D", "clk": "CP", "rst": "RSTN", "out": "Q"},
                tie_ports={"SI": 0, "SE": 0},
                port_order=("D", "SI", "SE", "CP", "RSTN", "Q"),
            )
            bank = RegSpace("multi_rst_both_parity", 4096, software_interface="apb4", parity_inject_sync=sync_cfg)
            r_a = Register("dom_a", parity=True, rst_domain="rst_a_n")
            r_a.add(Field("v", 8, sw_access=ReadWrite, hw_access=ReadOnly), 0)
            bank.add(r_a, 0x0)

            r_b = Register("dom_b", parity=True, rst_domain="rst_b_n")
            r_b.add(Field("v", 8, sw_access=ReadWrite, hw_access=ReadOnly), 0)
            bank.add(r_b, 0x4)

            comp = rtl_module.RegSpaceRTL(bank).u
            rtl = "\n".join(comp.verilog_def)

            self.assertIn("u_generic_cdc_sync_2ff_rst_a_n (", rtl)
            self.assertIn(".RSTN(rst_a_n),", rtl)
            self.assertIn("u_generic_cdc_sync_2ff_rst_b_n (", rtl)
            self.assertIn(".RSTN(rst_b_n),", rtl)
            self.assertIn("inject_en_0_rst_a_n", rtl)
            self.assertIn("inject_en_0_rst_b_n", rtl)
            self.assertIn(
                "if((parity_err_inject_ff_rst_a_n & parity_err_inject_ff_rst_b_n)) parity_hw_check_err = "
                "(dom_a_parity_check_err & dom_b_parity_check_err);",
                rtl,
            )

            comp.run_lint()
            elaborate_with_pyslang(GENERIC_SYNC_STUB, rtl)

    @unittest.skipUnless(shutil.which("iverilog") and shutil.which("vvp"), "requires Icarus Verilog")
    def test_held_level_staggered_resets(self):
        with self._clean_env():
            bank = RegSpace("dual", 4096, software_interface="apb4")
            for offset, name in enumerate(("a", "b")):
                reg = Register(f"dom_{name}", parity=True, rst_domain=f"rst_{name}_n")
                reg.add(Field("value", 32, sw_access=ReadWrite, hw_access=ReadOnly), 0)
                bank.add(reg, 4 * offset)
            unit = rtl_module.RegSpaceRTL(bank).u
            Path("bank.v").write_text("\n".join(unit.verilog_def) + "\n", encoding="utf-8")
            bench = """
module tb;
    reg clk = 0, ra = 0, rb = 0, inject = 0;
    wire result;
    always #5 clk = ~clk;
    DUT dut(.clk(clk), .rst_a_n(ra), .rst_b_n(rb), .parity_err_inject(inject),
        .paddr(32'd0), .psel(1'b0), .penable(1'b0), .pwrite(1'b0), .pwdata(32'd0),
        .pstrb(4'hf), .parity_hw_check_err(result));
    task tick(input expected);
        begin
            @(negedge clk);
            if (result !== expected) $fatal(1, "time %t result %b expected %b", $time, result, expected);
        end
    endtask
    initial begin
        repeat (3) tick(0);
        ra = 1; inject = 1;
        repeat (4) tick(0); // A has passed, B is still in reset
        rb = 1;
        force dut.dom_b_parity_bit = 4'h1;
        tick(1); // a real mismatch in B must still be reported
        release dut.dom_b_parity_bit;
        rb = 0; tick(0);
        rb = 1;
        repeat (3) tick(0);
        repeat (4) tick(1);
        inject = 0; tick(1); repeat (3) tick(0);
        inject = 1; repeat (3) tick(0); repeat (3) tick(1);
        rb = 0; repeat (2) tick(0);
        rb = 1; repeat (3) tick(0); tick(1);
        inject = 0; tick(1); repeat (2) tick(0);
        $finish;
    end
endmodule
"""
            Path("tb.sv").write_text(bench.replace("DUT dut", unit.module_name + " dut"), encoding="utf-8")
            subprocess.run(["iverilog", "-g2012", "-s", "tb", "-o", "sim", "bank.v", "tb.sv"], check=True)
            subprocess.run(["vvp", "sim"], check=True, timeout=10)

    def test_parameterized_external_cdc_sync_cell_generation_filelist_and_env(self):
        cell_dict = {
            "module_name": "generic_cdc_sync_2ff",
            "parameters": {"VT_TYPE": 0, "SYN_NUM": 2},
            "ports": {"data": "D", "clk": "CP", "rst": "RSTN", "out": "Q"},
            "tie_ports": {"SI": 0, "SE": 0},
            "port_order": ["D", "SI", "SE", "CP", "RSTN", "Q"],
        }

        bank = RegSpace("ext_sync_env", 4096, software_interface="apb4")
        reg = Register("status_cfg", parity=True)
        reg.add(Field("enable", 8, sw_access=ReadWrite, hw_access=ReadOnly), 0)
        bank.add(reg, 0x0)

        with patch.dict(
            os.environ,
            {
                cdc_module.ENV_PARITY_INJECT_MODE: "",
                cdc_module.ENV_PARITY_INJECT_PORT: "",
                cdc_module.ENV_PARITY_INJECT_SYNC: json.dumps(cell_dict),
            },
        ):
            comp = rtl_module.RegSpaceRTL(bank).u
            comp.output_dir = str(Path(self.temp_dir.name) / "rtl_out")
            comp.generate_verilog(iteration=True)
            comp.generate_filelist(abs_path=True)
            comp.run_lint()

            rtl_path = Path(comp.output_path) / f"{comp.module_name}.v"
            self.assertTrue(rtl_path.is_file())
            # External blackbox cell must NOT emit its own .v file or enter filelist.
            self.assertFalse((Path(comp.output_path) / "generic_cdc_sync_2ff.v").exists())
            filelist_text = (Path(comp.output_path) / "filelist.f").read_text(encoding="utf-8")
            self.assertNotIn("generic_cdc_sync_2ff.v", filelist_text)

            rtl = rtl_path.read_text(encoding="utf-8")
            self.assertIn("wire  u_generic_cdc_sync_2ff_SI;", rtl)
            self.assertIn("wire  u_generic_cdc_sync_2ff_SE;", rtl)
            self.assertIn("wire  u_generic_cdc_sync_2ff_Q ;", rtl)
            self.assertIn("assign parity_err_inject_ff = u_generic_cdc_sync_2ff_Q;", rtl)
            self.assertIn("assign u_generic_cdc_sync_2ff_SI = 1'b0;", rtl)
            self.assertIn("assign u_generic_cdc_sync_2ff_SE = 1'b0;", rtl)
            self.assertIn(".VT_TYPE(0),", rtl)
            self.assertIn(".SYN_NUM(2))", rtl)
            self.assertIn(".D(parity_err_inject),", rtl)
            self.assertIn(".Q(u_generic_cdc_sync_2ff_Q));", rtl)

            elaborate_with_pyslang(GENERIC_SYNC_STUB, rtl)

    def test_external_sync_cell_without_reset_port(self):
        with self._clean_env():
            sync_cfg = CdcSyncCellConfig(
                module_name="generic_cdc_sync_norst",
                instance_name="u_sync_norst",
                parameters={"STAGES": 2},
                ports={"data": "din", "clk": "clk", "rst": None, "out": "dout"},
            )
            bank = RegSpace("ext_norst", 4096, software_interface="apb4", parity_inject_sync=sync_cfg)
            reg = Register("ctrl", parity=True)
            reg.add(Field("x", 8, sw_access=ReadWrite, hw_access=ReadOnly), 0)
            bank.add(reg, 0x0)

            comp = rtl_module.RegSpaceRTL(bank).u
            rtl = "\n".join(comp.verilog_def)
            self.assertIn("generic_cdc_sync_norst #(", rtl)
            self.assertIn(".STAGES(2))", rtl)
            self.assertIn("u_sync_norst (", rtl)
            self.assertIn(".din(parity_err_inject),", rtl)
            self.assertIn(".clk(clk),", rtl)
            self.assertIn(".dout(u_sync_norst_dout));", rtl)

            comp.run_lint()
            elaborate_with_pyslang(NO_RST_SYNC_STUB, rtl)

    def test_sync_none_and_custom_inject_port_name(self):
        with self._clean_env():
            bank = RegSpace(
                "direct_inject_en",
                4096,
                software_interface="apb4",
                parity_inject_sync="none",
                parity_inject_port="inject_en",
            )
            reg = Register("ctrl", parity=True)
            reg.add(Field("x", 8, sw_access=ReadWrite, hw_access=ReadOnly), 0)
            bank.add(reg, 0x0)

            comp = rtl_module.RegSpaceRTL(bank).u
            rtl = "\n".join(comp.verilog_def)
            io_names = {sig.name_before_component for sig in comp.io_list}

            self.assertIn("inject_en", io_names)
            self.assertNotIn("parity_err_inject", io_names)
            self.assertNotIn("_sync_d0", rtl)
            self.assertIn("inject_en_d <= inject_en;", rtl)
            self.assertIn("assign inject_en_0 = (inject_en & (~inject_en_d));", rtl)
            self.assertIn("else if((~inject_en)) ctrl_cmp_out_inject <= 1'b0;", rtl)

            comp.run_lint()
            elaborate_with_pyslang(rtl)

    def test_legacy_mode_backward_compatibility(self):
        with self._clean_env():
            bank = RegSpace("legacy_parity", 4096, software_interface="apb4", parity_inject_mode="legacy")
            reg = Register("ctrl", parity=True)
            reg.add(Field("x", 8, sw_access=ReadWrite, hw_access=ReadOnly), 0)
            bank.add(reg, 0x0)

            comp = rtl_module.RegSpaceRTL(bank).u
            rtl = "\n".join(comp.verilog_def)

            self.assertIn("if(parity_err_inject) ctrl_parity_bit <= (~ctrl_parity_update);", rtl)
            self.assertIn("assign ctrl_parity_check_err = (ctrl_parity_check_bit != ctrl_parity_bit);", rtl)
            self.assertNotIn("inject_en_0", rtl)
            self.assertNotIn("cmp_out_inject", rtl)

            comp.run_lint()
            elaborate_with_pyslang(rtl)

    def test_module_name_preserved_with_regspacertl_overrides(self):
        with self._clean_env():
            bank = RegSpace("modname_check", 4096, software_interface="apb4")
            reg = Register("ctrl", parity=True)
            reg.add(Field("x", 8, sw_access=ReadWrite, hw_access=ReadOnly), 0)
            bank.add(reg, 0x0)

            default_comp = rtl_module.RegSpaceRTL(bank).u
            override_comp = rtl_module.RegSpaceRTL(
                bank,
                parity_inject_mode="comparator_bist",
                parity_inject_sync="none",
                parity_inject_port="parity_err_inject",
            ).u
            self.assertEqual(default_comp.module_name, override_comp.module_name)

    def test_invalid_configs_raise_value_error(self):
        with self._clean_env():
            bank = RegSpace("invalid_cfg", 4096, software_interface="apb4")
            reg = Register("ctrl", parity=True)
            reg.add(Field("x", 8, sw_access=ReadWrite, hw_access=ReadOnly), 0)
            bank.add(reg, 0x0)

            with self.assertRaises(ValueError):
                rtl_module.RegSpaceRTL(bank, parity_inject_mode="unknown_mode")
            with self.assertRaises(ValueError):
                rtl_module.RegSpaceRTL(bank, parity_inject_port="1bad_ident")
            with self.assertRaises(ValueError):
                rtl_module.RegSpaceRTL(bank, parity_inject_sync="invalid_token")
            with self.assertRaises(ValueError):
                rtl_module.RegSpaceRTL(bank, parity_inject_sync="{not-valid-json")
            with self.assertRaises(ValueError):
                CdcSyncCellConfig.from_mapping({"parameters": {"N": 2}})
            with self.assertRaises(ValueError):
                CdcSyncCellConfig(module_name="sync_cell", tie_ports={"SE": 2})

    def test_two_arg_uint_and_no_vendor_specific_cell_names(self):
        # Verify CdcSync.py also obeys 2-arg UInt compatibility and stays vendor-agnostic.
        for path in (Path(rtl_module.__file__), Path(cdc_module.__file__)):
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
            calls = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "UInt"
            ]
            self.assertTrue(all(len(node.args) <= 2 for node in calls), str(path))
            self.assertNotIn("byd" + "lib", source.lower(), str(path))


if __name__ == "__main__":
    unittest.main()
