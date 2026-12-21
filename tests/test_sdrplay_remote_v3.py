"""Non-hardware smoke tests for the dedicated SDRplay Remote source."""
import argparse
import sys
import types
from enum import Enum
from unittest.mock import patch


def run(simulate_csdr=False):
    if simulate_csdr:
        # Only for source-only test environments, never required on an OWRX host.
        package = types.ModuleType("pycsdr")
        types_module = types.ModuleType("pycsdr.types")
        modules = types.ModuleType("pycsdr.modules")
        types_module.AgcProfile = Enum("AgcProfile", {"Fast": "Fast", "Slow": "Slow"})
        types_module.Format = type("Format", (), {})
        modules.TcpSource = type("TcpSource", (), {})
        modules.Buffer = type("Buffer", (), {})
        sys.modules.update({"pycsdr": package, "pycsdr.types": types_module,
                            "pycsdr.modules": modules})

    from owrx.source.sdrplay_remote import SdrplayRemoteSource, SdrplayRemoteDeviceDescription, SDRPLAY_SETTINGS
    from owrx.source.soapy_remote import SoapyRemoteSource, SoapyRemoteDeviceDescription
    from owrx.source import SdrDeviceDescription
    from owrx.source.connector import ConnectorSource
    from owrx.source.sdrplay import SdrplayDeviceDescription
    from owrx.feature import FeatureDetector
    from owrx.soapy import SoapySettings
    from owrx.property import PropertyLayer, PropertyDeleted
    from owrx.modes import Modes

    assert issubclass(SdrplayRemoteSource, SoapyRemoteSource)
    assert issubclass(SdrplayRemoteDeviceDescription, SoapyRemoteDeviceDescription)
    assert isinstance(SdrDeviceDescription.getByType("sdrplay_remote"), SdrplayRemoteDeviceDescription)
    assert FeatureDetector().get_requirements("sdrplay_remote") == ["soapy_connector", "soapy_remote"]
    # Avoid probing unrelated external decoder executables while testing form construction.
    with patch.object(Modes, "getAvailableClientModes", return_value=[]):
        for cls in (SdrplayRemoteDeviceDescription, SoapyRemoteDeviceDescription):
            for method in ("getDeviceInputs", "getProfileInputs"):
                inputs = getattr(cls(), method)()
                ids = [i.id for i in inputs]
                if cls is SdrplayRemoteDeviceDescription:
                    assert set(SDRPLAY_SETTINGS) <= set(ids)
                    assert ids.count("rf_gain") == 1
                    assert "remote_driver" not in ids
                    assert next(i for i in inputs if i.id == "rf_gain").label == "IF gain reduction"
                else:
                    assert not set(SDRPLAY_SETTINGS) & set(ids)
                    assert next(i for i in inputs if i.id == "rf_gain").label != "IF gain reduction"
                    if method == "getDeviceInputs":
                        assert "remote_driver" in ids
    print("PASS: dynamic device lookup, feature registration, both settings forms, generic separation")

    # Exercise actual inherited source methods, without starting SDR hardware.
    source = object.__new__(SdrplayRemoteSource)
    source.commandMapper = None
    source.port = 12345
    source.controlPort = 12346
    for identifier in ("serial=123", "serial=123,driver=rtlsdr,remote:driver=airspy,remote=tcp://old",
                       "serial=123,remote:driver=sdrplay"):
        values = {"remote": "tcp://example:55132", "remote_driver": "rtlsdr", "device": identifier}
        parsed = SoapySettings.parse(identifier)
        result = source.buildSoapyDeviceParameters(parsed, values)
        assert SoapySettings.encode(result) == "serial=123,driver=remote,remote=tcp://example:55132,remote:driver=sdrplay"
        assert values["remote_driver"] == "rtlsdr"
    assert set(SDRPLAY_SETTINGS) <= set(source.getEventNames())
    source.props = PropertyLayer(remote="tcp://example:55132", device="serial=123", center_freq=7000000,
                                 samp_rate=500000, rf_gain=35, bias_tee=False, rf_notch=True,
                                 dab_notch=None, rfgain_sel=0, agc_setpoint=-30, iq_correction=True)
    source.sdrProps = source.props.filter(*source.getEventNames())
    values = source.getCommandValues()
    expected = "biasT_ctrl=false,rfnotch_ctrl=true,iqcorr_ctrl=true,rfgain_sel=0,agc_setpoint=-30"
    assert values["soapy_settings"] == expected
    assert values["device"] == "serial=123,driver=remote,remote=tcp://example:55132,remote:driver=sdrplay"
    command = source.getCommand()[0]
    assert "-t " + expected in command and "-g 35" in command
    print("PASS: forced remote driver, serial and address, startup command and false/zero/None values")

    with patch.object(ConnectorSource, "onPropertyChange") as callback:
        source.onPropertyChange({"rfgain_sel": 0, "dab_notch": PropertyDeleted, "center_freq": 7000000,
                                 "remote_driver": "rtlsdr"})
        assert callback.call_args[0][0] == {"center_freq": 7000000, "settings": expected}
        source.onPropertyChange({"rf_gain": "auto"})
        assert callback.call_args[0][0] == {"rf_gain": "auto"}
    generic = object.__new__(SoapyRemoteSource)
    assert generic.getSoapySettingsMappings() == {}
    assert generic.buildSoapySettings(source.props) == {}
    print("PASS: live property mapping, AGC forwarding, no SDRplay mappings in generic source")
    ranges = SdrplayRemoteDeviceDescription().getSampleRateRanges()
    native = SdrplayDeviceDescription().getSampleRateRanges()
    assert [(r.start, r.end) for r in ranges] == [(r.start, r.end) for r in native]
    assert all(any(r.isInRange(rate) for r in ranges) for rate in (125000, 250000, 500000, 768000, 1000000, 4000000))
    print("PASS: native SDRplay sample-rate validation")
    if not simulate_csdr:
        from owrx.config.core import CoreConfig
        CoreConfig.load()
        assert FeatureDetector().is_available("sdrplay_remote"), "SoapyRemote requirements are not available"
        print("PASS: installed SoapyRemote feature requirements")
    print("All non-hardware checks passed; no physical SDR or HTTP server was started.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--simulate-csdr", action="store_true")
    args = parser.parse_args()
    run(args.simulate_csdr)
