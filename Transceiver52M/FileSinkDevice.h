/*
* File-sink radio device for the OpenBTS transceiver.
*
* This software is distributed under multiple licenses; see the COPYING file in
* the main directory for licensing information for this specific distribution.
*
* Instead of a radio, the transceiver's downlink samples are written to a file,
* paced in real time, and the uplink is faint noise. Nothing is transmitted, so a
* cell can be run on a bench with no RF at all, and what it would have sent is kept
* exactly, with its configured identity, as ground truth for receive-side analysis.
*
* Enabled from runTransceiver by OPENBTS_FILESINK=<path prefix>; it writes
* <prefix>.cf32 (::complex float32, little-endian, at the TX rate, centred on the
* tuned TX frequency) and <prefix>.json (rate, centre, identity, counts).
* OPENBTS_FILESINK_SECONDS caps the recording (default 30 s, ~260 MB at 4 sps).
*/

#ifndef __FILE_SINK_DEVICE_H__
#define __FILE_SINK_DEVICE_H__

#include "radioDevice.h"

#include <chrono>
#include <cstdio>
#include <mutex>
#include <string>

class FileSinkDevice: public RadioDevice {

public:
  /** sps: samples per symbol of the TX side (the RX side runs at 1 sps, as the B2xx
      path in UHDDevice does). identityJson: a JSON object (text) recorded in the
      sidecar, e.g. the cell's configured MCC/MNC/LAC/CI/BSIC/ARFCN. */
  FileSinkDevice(int sps, const std::string &prefix, double maxSeconds,
                 const std::string &identityJson);
  ~FileSinkDevice();

  int open(const std::string &args, ReferenceType ref, const std::string &subdev = "");
  bool start();
  bool stop();

  enum TxWindowType getWindowType() { return TX_WINDOW_FIXED; }
  void setPriority() { }

  int readSamples(short *buf, int len, bool *overrun,
                  TIMESTAMP timestamp = 0xffffffff,
                  bool *underrun = 0,
                  unsigned *RSSI = 0);
  int writeSamples(short *buf, int len, bool *underrun,
                   TIMESTAMP timestamp,
                   bool isControl = false);

  bool updateAlignment(TIMESTAMP timestamp) { return true; }

  bool setTxFreq(double wFreq);
  bool setRxFreq(double wFreq);

  TIMESTAMP initialWriteTimestamp(void) { return 0; }
  TIMESTAMP initialReadTimestamp(void) { return 0; }

  /** the same scaling as UHDDevice, so the file is at the level a B210 would get */
  double fullScaleInputValue() { return 32000 * 0.3; }
  double fullScaleOutputValue() { return 32000; }

  double setRxGain(double dB) { rxGain = dB; return rxGain; }
  double getRxGain(void) { return rxGain; }
  double maxRxGain(void) { return 73.0; }
  double minRxGain(void) { return 0.0; }
  double setTxGain(double dB) { txGain = dB; return txGain; }
  double maxTxGain(void) { return 89.75; }
  double minTxGain(void) { return 0.0; }

  double getTxFreq() { return txFreq; }
  double getRxFreq() { return rxFreq; }
  double getSampleRate() { return txRate; }
  double numberRead() { return (double) samplesRead; }
  double numberWritten() { return (double) samplesWritten; }

private:
  void writeSidecar();                     // caller holds mLock
  void closeFile();                        // caller holds mLock
  double elapsedSeconds() const;
  size_t writeIQ(const short *buf, size_t n);
  size_t writeZeros(size_t n);

  const int sps;
  const double txRate;                     ///< GSMRATE * sps, TX timestamps count these
  const double rxRate;                     ///< GSMRATE, RX timestamps count these
  const std::string prefix;
  const std::string identityJson;
  const unsigned long long maxSamples;

  std::mutex mLock;
  FILE *file;
  bool started;
  bool full;                               ///< the cap was reached; samples are dropped
  bool haveNext;
  TIMESTAMP nextWriteTs;                   ///< TX ticks: where the file's timeline is up to
  TIMESTAMP firstWriteTs;
  unsigned long long samplesRead;
  unsigned long long samplesWritten;       ///< samples the transceiver handed over
  unsigned long long samplesInFile;        ///< including zero-filled gaps
  unsigned long long zeroFilled;
  unsigned long long lateWrites;
  bool underrunFlag;
  double txFreq, rxFreq, rxGain, txGain;
  double startUnix;
  std::chrono::steady_clock::time_point t0;
  unsigned noiseState;
};

#endif
