"""ASIC synthesis paths for LogikBench.

Targets are named '<tool>_<pdk>', matching the FPGA '<vendor>_<part>' scheme.
Three flavors:
  * 'yosys_<pdk>' (e.g. 'yosys_freepdk45') -> the custom 'lbflow' ASIC path
    (Yosys synthesis plus OpenSTA timing) for a single-liberty PDK;
  * 'tardigrade_<pdk>' (e.g. 'tardigrade_freepdk45') -> the same lbflow path
    with tardigrade as the synthesis mapper instead of yosys;
  * 'lhd_<pdk>' (e.g. 'lhd_asap7') -> LiveHD synthesis plus OpenSTA timing;
  * 'lhd' -> LiveHD synthesis with its default Liberty and no timing stage;
  * 'sc_<pdk>' (e.g. 'sc_asap7') -> the official SC target (PDK + libraries +
    scenarios) run through SiliconCompiler's 'asicflow'. SC names its setup
    modules '<pdk>_demo', so a pdk->module lookup maps 'sc_asap7'->'asap7_demo'.

Timing constraints come from each benchmark's own SDC (its 'sdc' fileset),
which declares its signal lists and then sources the PDK tech.tcl (ns->unit
scaling plus knobs) and the shared default.sdc. lb --clk (always nanoseconds)
is injected as LB_CLK_NS. Benchmarks that ship no SDC run unconstrained.
"""

import glob
import importlib
import os
import math
import re
import pkgutil
import shutil
import sys

import siliconcompiler.targets as sc_targets
from siliconcompiler import ASIC
from siliconcompiler.metrics import ASICMetricsSchema
from logikbench.flows.pnr.asic import ASICPnR
from logikbench.flows.sta.asic import ASICSta
from lambdalib.ramlib import RAMTechLib

from logikbench.flows.syn import ASICSynthesis
from logikbench.common import (_base_project, _set_range, _quiet,
                               read_netlist_cache,
                               write_netlist_cache)

# The default clock period is NOT overridden here: when 'lb --clk' is not given
# each PDK's tech.tcl provides LB_CLK_NS (and the ns->unit scaling), so the
# clock is derived from tech.tcl (see _abc_clk_period / _write_sc_wrapper).

# Shared ASIC constraint files under logikbench/targets. The per-PDK tech.tcl
# (timing knobs + ns->unit scaling) and the shared default.sdc are sourced by
# each benchmark's own SDC via LB_TECH_FILE / LB_DEFAULT_SDC.
_TARGETS_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "targets")

_DEFAULT_SDC = os.path.join(_TARGETS_DIR, "default.sdc")


def _tech_tcl(pdk):
    """Absolute path to a PDK's tech.tcl (timing knobs + ns->unit scaling)."""
    return os.path.join(_TARGETS_DIR, pdk, "tech.tcl")


# lb-facing renames: a few internal names get shorter target tokens. The SC
# target module (e.g. 'skywater130_demo') and the mapper Task ('tardigrade')
# keep their names; only the token shown in lb targets changes.
_PDK_RENAME = {"skywater130": "sky130"}       # SC pdk stem -> lb pdk token
# The lb tool token equals the mapper name (yosys, tardigrade) -- no
# abbreviation, so the target/result-file token reads 'tardigrade_<pdk>'.


def _pdk_of(module):
    """lb-facing PDK name for an SC target module ('asap7_demo' -> 'asap7').
    A few are shortened for lb targets (e.g. 'skywater130_demo' -> 'sky130');
    this same name is used for the target token and the targets/<pdk> tech dir."""
    pdk = module[:-len("_demo")] if module.endswith("_demo") else module
    return _PDK_RENAME.get(pdk, pdk)


# Raw SC built-in target module names (e.g. 'asap7_demo'), discovered from
# siliconcompiler.targets so we track SC's set rather than mirroring it. These
# are the names passed to the SC setup function; lb exposes them as 'sc_<pdk>'.
# Real PDK targets are SC's '<pdk>_demo' modules; skip helper modules that are
# not standard-cell PDKs (e.g. '_utils', the 'dvflow_cocotb' DV flow), which
# would otherwise show up as bogus targets like 'sc__utils'. 'interposer' is a
# demo module but has no standard cells, so it is not a benchmark target either.
_SC_MODULES = sorted(m.name for m in pkgutil.iter_modules(sc_targets.__path__)
                     if m.name.endswith("_demo")
                     and m.name != "interposer_demo")

# pdk -> SC target module ('asap7' -> 'asap7_demo'): the name lookup that maps
# an lb ASIC target's pdk back to the SC setup module (SC names them '_demo').
_SC_MODULE = {_pdk_of(m): m for m in _SC_MODULES}

# All std-cell PDKs. Both the SC asicflow and the lbflow paths (yosys /
# tardigrade) run on the full set.
_SC_PDKS = sorted(_SC_MODULE)
_LBFLOW_PDKS = list(_SC_PDKS)

# lb-facing ASIC target names, all '<tool>_<pdk>' to match the FPGA
# '<vendor>_<part>' scheme (tool/company first, part/pdk second):
#   sc_<pdk>     -> SC 'asicflow' (PDK + libs + scenarios, through P&R)
#   yosys_<pdk>  -> lbflow: yosys synthesis + OpenSTA timing (no P&R)
#   tardigrade_<pdk> -> lbflow with tardigrade as the synthesis mapper
SC_TARGETS = [f"sc_{pdk}" for pdk in _SC_PDKS]
# sc-lhd_<pdk> -> the same SC asicflow P&R, started from the LiveHD netlist
SC_LHD_TARGETS = [f"sc-lhd_{pdk}" for pdk in _SC_PDKS]
YOSYS_TARGETS = [f"yosys_{pdk}" for pdk in _LBFLOW_PDKS]
TARDIGRADE_TARGETS = [f"tardigrade_{pdk}" for pdk in _LBFLOW_PDKS]
LHD_TARGETS = [f"lhd_{pdk}" for pdk in _LBFLOW_PDKS]
# sta_<pdk> -> OpenSTA on lb syn's cached netlist (no synth/P&R)
STA_TARGETS = [f"sta_{pdk}" for pdk in _SC_PDKS]


def _sc_target(name):
    """Return the SC built-in target setup function for 'name', or None.

    Resolves siliconcompiler.targets.<name> dynamically. Helper callables in
    the package (ASIC, asic_target) are defined in the package itself, so a
    real target is one whose function lives in its own '<name>' submodule."""
    if name not in _SC_MODULES:
        return None
    module = importlib.import_module(f"{sc_targets.__name__}.{name}")
    return getattr(module, name, None)


def _setup_libcorners(proj):
    """Libcorners of the scenario STA checks setup on.

    These are the corners yosys should map against so lbflow synthesis matches
    sign-off (mirrors SC's ASICSynthesis._determine_synthesis_corner on the
    asicflow path). Prefer a scenario whose 'check' includes 'setup'; fall back
    to the first scenario that names a libcorner. Empty if no scenario defines a
    libcorner (unconstrained run)."""
    scenarios = proj.getkeys("constraint", "timing", "scenario")

    def libcorner(s):
        return proj.get("constraint", "timing", "scenario", s, "libcorner") or []

    for s in scenarios:
        checks = proj.get("constraint", "timing", "scenario", s, "check") or []
        if "setup" in checks and libcorner(s):
            return list(libcorner(s))
    for s in scenarios:
        if libcorner(s):
            return list(libcorner(s))
    return []


def _mapping_liberties(proj):
    """Setup-corner timing liberties of the full standard-cell library set.

    Feeds the yosys ASIC synthesis 'liberty' var on the lbflow path: the mainlib
    PLUS the extra Vt std-cell asiclib variants (RVT/LVT/SLVT for asap7), so the
    mapper can pick cells across all Vt flavors, matching the SC asicflow. Macro
    libraries (RAMTechLib, e.g. SRAM) are NOT mapping targets -- they are read
    as blackboxes instead (see _macro_liberties) -- so they are skipped here.

    yosys maps against the corner(s) the setup scenario names (see
    _setup_libcorners), the same corner SC's own synthesis uses, so lbflow
    synthesis tracks the corner STA signs off setup/fmax on and the two stay
    correlated. asap7 also splits each library by cell group into several files,
    so we return all of them and yosys maps against each (dfflibmap/abc take
    repeated -liberty flags).
    """
    delaymodel = proj.get("asic", "delaymodel")
    corners = _setup_libcorners(proj)
    names = [proj.get("asic", "mainlib")] + list(proj.get("asic", "asiclib"))
    libs = []
    for name in names:
        lib = proj.get("library", name, field="schema")
        if isinstance(lib, RAMTechLib):
            continue
        for corner in corners:
            if not lib.valid("asic", "libcornerfileset", corner, delaymodel):
                continue
            for fs in lib.get("asic", "libcornerfileset", corner, delaymodel):
                for f in (lib.get_file(fileset=fs) or []):
                    s = str(f)
                    if s.endswith((".lib", ".lib.gz")):
                        libs.append(s)
    return sorted(set(libs))


def _dont_use_cells(proj):
    """Liberty cell-name patterns the mapper must never use.

    Exactly the groups the yosys ASIC script hands `abc -dont_use` (see
    tools/yosys/scripts/asic/synthesis_asic.tcl): the PDK's dontuse list plus
    its hold, clock-buffer, clock-gate and clock-logic cells. LiveHD reads
    no PDK config, so the lhd task stamps these into the staged Liberty as
    `dont_use : true` and pass.abc skips them like any Liberty-marked cell.
    """
    lib = proj.get("library", proj.get("asic", "mainlib"), field="schema")
    patterns = []
    for group in ("dontuse", "hold", "clkbuf", "clkgate", "clklogic"):
        if lib.valid("asic", "cells", group):
            patterns += list(lib.get("asic", "cells", group) or [])
    return sorted(set(patterns))


def _driver_cell(proj):
    """The PDK's yosys driving cell (`set_driving_cell` in abc's constraints).

    Handed to LiveHD as `abc.boundary_drive` so both mappers buffer a primary
    input's fanout against the same driver.
    """
    lib = proj.get("library", proj.get("asic", "mainlib"), field="schema")
    if lib.valid("tool", "yosys", "driver_cell"):
        return lib.get("tool", "yosys", "driver_cell") or ""
    return ""


def _macro_liberties(proj):
    """Setup-corner NLDM liberties of the ASIC macro libraries (e.g. SRAM).

    A hard macro (like the SRAM the lambdalib memory alias binds) ships as a
    liberty + LEF blackbox, no synthesizable RTL. The lbflow yosys synth reads
    these as '-lib' blackboxes BEFORE the design so an instantiated macro stays
    a blackbox instead of being synthesized to flip-flops (matching the SC
    asicflow). Only RAMTechLib libraries are macros; the extra Vt std-cell
    asiclibs are mapping cells, not macros, so they are skipped.
    """
    delaymodel = proj.get("asic", "delaymodel")
    corners = _setup_libcorners(proj)
    libs = []
    for name in proj.get("asic", "asiclib"):
        lib = proj.get("library", name, field="schema")
        if not isinstance(lib, RAMTechLib):
            continue
        for corner in corners:
            if not lib.valid("asic", "libcornerfileset", corner, delaymodel):
                continue
            for fs in lib.get("asic", "libcornerfileset", corner, delaymodel):
                for f in (lib.get_file(fileset=fs) or []):
                    s = str(f)
                    if s.endswith((".lib", ".lib.gz")):
                        libs.append(s)
    return sorted(set(libs))


def _blackbox_verilog(proj):
    """Verilog blackbox models of ASIC libraries that ship them (e.g. I/O).

    Some libraries provide no liberty, only empty Verilog blackbox modules --
    the asap7 'fakeio7' I/O library is the case in point: its pad macros
    (FAKEIO7_*) exist only as blackbox verilog (blackbox/model.v), no NLDM.
    Those must be read into yosys as blackboxes BEFORE the design so an
    instantiated pad cell links to a blackbox module (and survives in the
    netlist) instead of erroring as an unknown module. Mirrors the SC asicflow,
    which reads each asiclib's 'tool/yosys/blackbox_fileset' verilog
    (sc_synth_asic.tcl). Libraries without a blackbox fileset (the std cells,
    which map via liberty) contribute nothing.
    """
    files = []
    for name in proj.get("asic", "asiclib"):
        lib = proj.get("library", name, field="schema")
        if not lib.valid("tool", "yosys", "blackbox_fileset"):
            continue
        for fs in lib.get("tool", "yosys", "blackbox_fileset"):
            for f in (lib.get_file(fileset=fs) or []):
                s = str(f)
                if s.endswith((".v", ".sv")):
                    files.append(s)
    return sorted(set(files))


def _bench_sdc(design):
    """The benchmark's own SDC path from its 'sdc' fileset, or '' if none.

    The SDC (when a benchmark ships one) declares its signal lists and sources
    the tech.tcl and default.sdc handed to it via LB_TECH_FILE / LB_DEFAULT_SDC.
    """
    if not design.has_fileset("sdc"):
        return ""
    files = design.get_file(fileset="sdc")
    return files[0] if files else ""


def _lhd_delay_ps():
    """The mapper delay target (ps): the same -D the yosys recipe gives abc.

    tools/yosys/scripts/asic/synthesis_asic.tcl maps with 'abc -D 1' (and
    upsize/dnsize -D 1), a target below any achievable period, so its mapping
    is fully delay-driven whatever the clock. LiveHD maps against the same
    target so both mappers chase the same objective; the clock itself still
    reaches LiveHD through the shared SDC (synth.sdc), as it reaches OpenSTA.
    """
    script = os.path.join(os.path.dirname(__file__), "tools", "yosys",
                          "scripts", "asic", "synthesis_asic.tcl")
    with open(script) as stream:
        match = re.search(r"^\s*yosys\s+abc\s+.*?-D\s+([0-9.eE+]+)",
                          stream.read(), re.MULTILINE)
    if not match:
        raise ValueError(f"{script} has no 'yosys abc ... -D <ps>' target")
    delay = float(match.group(1))
    if not math.isfinite(delay) or delay <= 0:
        raise ValueError("the yosys abc -D target must be a positive finite ps value")
    return f"{delay:g}"


def _lhd_io_load_ff(pdk, liberties):
    """The SDC output load (tech.tcl LB_LOAD) in fF for LiveHD synth.io_load.

    LB_LOAD is stated in the PDK Liberty's capacitance unit; OpenSTA applies it
    with set_load. LiveHD's synth.io_load is in fF, so it is scaled by the
    capacitive_load_unit of the mapping Liberty. Without it LiveHD maps against
    its own default output load and not the one the shared STA measures.
    """
    from logikbench.tools.lhd.liberty import _read, _units
    with open(_tech_tcl(pdk)) as stream:
        match = re.search(r"^\s*set\s+LB_LOAD\s+([0-9.eE+-]+)",
                          stream.read(), re.MULTILINE)
    if not match or not liberties:
        return ""
    unit = _units(_read(liberties[0])).get("capacitance")
    if not unit:
        return ""
    return f"{float(match.group(1)) * unit / 1e-15:g}"


def _write_sc_wrapper(builddir, name, target, clk_ns, bench_sdc):
    """Write the SDC wrapper (always) and return its (absolute) path.

    The flow reads only this wrapper: SC's STA has no earlier hook to set the
    LB_* variables. It sets the tech/default paths, then sources the benchmark's
    own SDC when it ships one (bench_sdc), otherwise the shared default.sdc
    (which guardbands sensible defaults). LB_CLK_NS is injected only when 'lb
    --clk' (clk_ns) is given; otherwise the PDK's tech.tcl supplies its default.
    Written inside the benchmark's run dir (<builddir>/<name>/<name>.sdc) with an
    absolute path so SC resolves it regardless of design dataroot.
    """
    path = os.path.abspath(os.path.join(builddir, name, f"{name}.sdc"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    src = bench_sdc if bench_sdc else _DEFAULT_SDC
    clk_line = f"set LB_CLK_NS {clk_ns}\n" if clk_ns is not None else ""
    with open(path, "w") as f:
        f.write(
            "# Generated by logikbench (asic.py): SDC wrapper. Injects lb --clk\n"
            "# (ns, only when given) + tech/default paths, then sources the\n"
            "# benchmark SDC if it ships one, else the shared default.sdc.\n"
            f"{clk_line}"
            f"set LB_TECH_FILE {{{_tech_tcl(_pdk_of(target))}}}\n"
            f"set LB_DEFAULT_SDC {{{_DEFAULT_SDC}}}\n"
            f"source {{{src}}}\n")
    return path


def _setup_asic_project(design, setup_target, builddir, quiet, timeout, clk_ns):
    """Build the ASIC project shared by both ASIC paths (caller sets the flow).

    Configures the PDK, standard-cell library, and timing scenarios via the SC
    built-in target 'setup_target', and attaches the benchmark SDC (through the
    LB_* wrapper) to a dedicated 'lbsdc' fileset so SC's STA reads it. A
    benchmark with no SDC runs unconstrained.
    """
    proj = ASIC(design)
    proj.set("option", "builddir", builddir)
    if timeout is not None:
        proj.set("option", "timeout", timeout)
    _quiet(proj, quiet)
    # Load the design (and its lambdalib memory deps, e.g. la_spram) BEFORE the
    # PDK target: the target (e.g. asap7_demo) registers the PDK's lambdalib
    # aliases (fakeram etc.), and alias() only binds memories already present.
    proj.add_fileset("rtl")
    _sc_target(setup_target)(proj)
    # Per-target design setup (scgallery-style), if the benchmark registered one.
    if hasattr(design, "process_setups"):
        design.process_setups(_pdk_of(setup_target), proj)
    # Always attach the generated SDC wrapper (in its own 'lbsdc' fileset): it
    # injects the LB_* vars and sources the benchmark SDC if present, else the
    # shared default.sdc. So every benchmark is constrained even with no own SDC.
    wrapper = _write_sc_wrapper(builddir, design.name, setup_target, clk_ns,
                                _bench_sdc(design))
    design.add_file(wrapper, fileset="lbsdc")
    proj.add_fileset("lbsdc")
    return proj


def _run_lbflow(design, target, options, builddir, quiet, start, stop, timeout,
                clk_ns=None, lintonly=False):
    """ASIC flow: synthesis plus the shared SC OpenSTA timing, without P&R.

    The target '<tool>_<pdk>' selects the mapper: 'yosys_<pdk>' runs yosys,
    'tardigrade_<pdk>' runs tardigrade, and 'lhd_<pdk>' runs LiveHD. All reuse
    the matching SC target
    (via the pdk->module lookup) for PDK/library/single-corner setup, then run
    the same SC OpenSTA timing node. LiveHD's mapped SystemVerilog output is
    normalized to equivalent structural Verilog without remapping it. 'options' pass
    through to the active mapper verbatim.
    """
    tool, pdk = target.split("_", 1)
    proj = _setup_asic_project(design, _SC_MODULE[pdk], builddir, quiet,
                               timeout, clk_ns)
    proj.set_flow(ASICSynthesis(tool=tool))

    def synvar(key, value):
        proj.set("tool", tool, "task", "synthesis", "var", key, value)

    synvar("liberty", _mapping_liberties(proj))
    if tool == "yosys":
        synvar("mode", "asic")
        synvar("ignore_initial",
               bool(getattr(design, "ignore_initial", False)))
        # hard-macro liberties read as blackboxes so an instantiated SRAM (via
        # the lambdalib memory alias) stays a macro instead of mapping to flops.
        synvar("macrolib", _macro_liberties(proj))
        # verilog blackbox models for libraries that ship no liberty (e.g. the
        # asap7 fakeio7 I/O pad macros), read as blackboxes so instantiated pad
        # cells link and survive in the netlist instead of erroring as unknown.
        synvar("blackbox", _blackbox_verilog(proj))
    elif tool == "tardigrade":
        # tardigrade re-derives the PDK mapping defaults by importing SC's
        # 'siliconcompiler.targets.<pdk>_demo' -- the same target module
        # logikbench set the project up with above -- so it needs the SC pdk
        # stem (e.g. 'skywater130'), NOT the lb display token (e.g. 'sky130').
        # Feed it the canonical stem so both mappers resolve the PDK identically
        # rather than the tardigrade path re-deriving it from a renamed token.
        synvar("pdk", _SC_MODULE[pdk][:-len("_demo")])
    elif tool == "lhd":
        synvar("pdk", pdk)
        synvar("delay_ps", _lhd_delay_ps())
        synvar("io_load_ff",
               _lhd_io_load_ff(pdk, _mapping_liberties(proj)))
        # The SDC wrapper the shared OpenSTA node reads: LiveHD maps against the
        # same clocks, I/O delays, input driver and output load.
        sdc = design.get_file(fileset="lbsdc")
        if sdc:
            synvar("sdc", os.path.abspath(str(sdc[0])))
        synvar("library_cache", os.path.abspath(os.path.dirname(builddir)))
        synvar("opensta_netlist", True)
        synvar("macrolib", _macro_liberties(proj))
        synvar("blackbox", _blackbox_verilog(proj))
        synvar("dontuse", _dont_use_cells(proj))
        synvar("driver_cell", _driver_cell(proj))
    if options:
        synvar("options", options.split() if tool == "tardigrade" else options)
    if lintonly:
        # elaborate-only: the mapper parses the RTL then stops before synth;
        # stop after the synthesis node so the timing node (no netlist) is
        # skipped.
        synvar("lintonly", True)
        stop = "synthesis"
    _set_range(proj, start, stop)
    proj.run()
    if not quiet:
        proj.summary()


def _run_lhd_default(design, options, builddir, quiet, start, stop, timeout,
                     lintonly=False):
    """Run LiveHD's self-contained synthesis without an LB PDK target.

    `lhd synth` resolves its own default Liberty (normally through
    HAGENT_TECH_DIR). With no PDK target there is no comparable SC timing
    corner, so this mode reports synthesis metrics only.
    """
    proj = _base_project(design, builddir, ASICMetricsSchema(), quiet, timeout)
    proj.add_fileset("rtl")
    proj.set_flow(ASICSynthesis(tool="lhd", timing=False))
    proj.set("tool", "lhd", "task", "synthesis", "var", "options", options)
    proj.set("tool", "lhd", "task", "synthesis", "var", "lintonly",
             bool(lintonly))
    _set_range(proj, start, stop)
    proj.run()
    if not quiet:
        proj.summary()


def _ensure_synth_netlist(design, pdk, group, cache_root, quiet, timeout,
                          clk_ns, synth="yosys"):
    """Return the cached 'synth' (yosys or lhd) netlist for (design, pdk),
    synthesizing it first on a cache miss.

    lb pnr and lb sta both start from the netlist that lb syn produces. A miss
    usually just means syn has not run yet, so instead of erroring we run the
    same yosys synthesis inline, cache the result under the 'yosys_<pdk>' token
    (exactly where lb syn would have written it), and return it. The inline
    synthesis builds in the yosys target tree, not the caller's pnr/sta tree,
    so the two never share a job directory.
    """
    syn_token = f"{synth}_{pdk}"
    netlist = read_netlist_cache(cache_root, syn_token, group, design.name,
                                 design)
    if netlist is not None:
        return netlist
    print(f"{design.name}: no cached '{syn_token}' netlist; "
          f"running synthesis first.", file=sys.stderr)
    syn_builddir = os.path.join(cache_root, syn_token, group)
    shutil.rmtree(os.path.join(syn_builddir, design.name), ignore_errors=True)
    # stop after the synthesis node: its .vg is all pnr/sta need, so skip STA.
    _run_lbflow(design, syn_token, None, syn_builddir, quiet, None,
                "synthesis", timeout, clk_ns)
    odir = os.path.join(syn_builddir, design.name, "job0", "synthesis", "0",
                        "outputs")
    vgs = glob.glob(os.path.join(odir, "*.vg"))
    if not vgs:
        raise ValueError(
            f"{design.name}: inline synthesis produced no netlist "
            f"for '{syn_token}'")
    write_netlist_cache(cache_root, syn_token, group, design.name, vgs[0],
                        design)
    return read_netlist_cache(cache_root, syn_token, group, design.name,
                              design)


def _stage_netlist(netlist, design, builddir):
    """Return the cached netlist under the name the OpenROAD tasks read.

    The cache keys a netlist by benchmark name (<name>.vg), but the import node
    passes the file on by its basename and the OpenROAD tasks read
    inputs/<topmodule>.vg. A benchmark whose top module differs from its name
    (e.g. fsm, top parametric_fsm_benchmark) would find no input, so copy it to
    <builddir>/<name>/<topmodule>.vg.
    """
    top = design.get_topmodule("rtl")
    if os.path.basename(netlist) == f"{top}.vg":
        return os.path.abspath(netlist)
    staged = os.path.abspath(os.path.join(builddir, design.name, f"{top}.vg"))
    os.makedirs(os.path.dirname(staged), exist_ok=True)
    shutil.copyfile(netlist, staged)
    return staged


def _run_scflow(design, target, group, cache_root, builddir, quiet, start, stop,
                timeout, clk_ns=None, lintonly=False):
    """`lb pnr` ASIC path: place-and-route a *cached* synthesized netlist through
    OpenROAD (asicflow backend, floorplan -> detailed route). No synthesis: the
    netlist comes from `lb syn` (default: the yosys netlist), and is synthesized
    inline on a cache miss. 'target' is 'sc_<pdk>' (the yosys netlist) or
    'sc-lhd_<pdk>' (the LiveHD netlist); the cache lives at
    <cache_root>/netlists/<synth>_<pdk>/<group>/<name>.vg. Both netlists go
    through the identical P&R flow and settings."""
    tool, pdk = target.split("_", 1)
    synth = "lhd" if tool == "sc-lhd" else "yosys"
    # start from lb syn's cached netlist; synthesize on a miss
    netlist = _ensure_synth_netlist(design, pdk, group, cache_root, quiet,
                                    timeout, clk_ns, synth=synth)

    proj = _setup_asic_project(design, _SC_MODULE[pdk], builddir, quiet,
                               timeout, clk_ns)
    proj.set_flow(ASICPnR())
    # feed the cached netlist to the import entry node (ImportFilesTask)
    proj.set("tool", "builtin", "task", "importfiles", "var", "file",
             _stage_netlist(netlist, design, builddir))
    # LogikBench designs are IO-dominated (wide buses, tiny logic), so the
    # demo's 40%-utilization die can't fit the pins on its perimeter. Grow the
    # die with a low utilization. Keep the default 2-track pin spacing: pins on
    # adjacent tracks break the asap7 M4/M5 end-of-line keepout between pin
    # shapes, which detailed route cannot repair (mux: 1105 DRCs after 31
    # iterations with 1 track, 0 after 7 iterations with 2).
    proj.constraint.area.set_density(10)
    proj.set("tool", "openroad", "task", "pin_placement", "var",
             "ppl_arguments", ["-min_distance", "2", "-min_distance_in_tracks"])
    _set_range(proj, start, stop)
    proj.run()
    if not quiet:
        proj.summary()


def _run_sta(design, target, group, cache_root, builddir, quiet, start, stop,
             timeout, clk_ns=None, lintonly=False):
    """`lb sta` ASIC path: OpenSTA on a *cached* synthesized netlist (fmax,
    slacks) -- no P&R. The netlist comes from `lb syn` and is synthesized inline
    on a cache miss. 'target' is 'sta_<pdk>'; the cache lives at
    <cache_root>/netlists/yosys_<pdk>/<group>/<name>.vg."""
    pdk = target.split("_", 1)[1]
    netlist = _ensure_synth_netlist(design, pdk, group, cache_root, quiet,
                                    timeout, clk_ns)

    proj = _setup_asic_project(design, _SC_MODULE[pdk], builddir, quiet,
                               timeout, clk_ns)
    proj.set_flow(ASICSta())
    proj.set("tool", "builtin", "task", "importfiles", "var", "file",
             _stage_netlist(netlist, design, builddir))
    _set_range(proj, start, stop)
    proj.run()
    if not quiet:
        proj.summary()
