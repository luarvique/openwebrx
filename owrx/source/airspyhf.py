from owrx.source.soapy import SoapyConnectorSource, SoapyConnectorDeviceDescription
from owrx.form.input.validator import Range
from typing import List


class AirspyhfSource(SoapyConnectorSource):
    def getDriver(self):
        return "airspyhf"

    def postStart(self):
        super().postStart()
        rate = self.sdrProps["samp_rate"]
        # Making sure sample rate change actually happens
        self.sendControlMessage({"samp_rate": 456000 if rate != 456000 else 768000})
        self.sendControlMessage({"samp_rate": rate})


class AirspyhfDeviceDescription(SoapyConnectorDeviceDescription):
    def getName(self):
        return "Airspy HF+ or Discovery"

    def supportsPpm(self):
        # not currently supported by the SoapySDR module.
        return False

    def getSampleRateRanges(self) -> List[Range]:
        return [
            Range(192000),
            Range(256000),
            Range(384000),
            Range(456000),
            Range(512000),
            Range(650000),
            Range(768000),
            Range(912000),
            Range(1024000),
            Range(1475000),
        ]
