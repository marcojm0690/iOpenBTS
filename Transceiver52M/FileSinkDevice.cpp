/*
* File-sink radio device for the OpenBTS transceiver. See FileSinkDevice.h.
*
* This software is distributed under multiple licenses; see the COPYING file in
* the main directory for licensing information for this specific distribution.
*
* Standard library only (no CommonLibs), so it compiles and can be checked on its own.
*/

#include "FileSinkDevice.h"

#include <algorithm>
#include <cerrno>
#include <cmath>
#include <cstring>
#include <iostream>
#include <thread>
#include <vector>

namespace {

std::string jsonString(const std::string &s)
{
  std::string out = "\"";
  for (char c : s) {
    if (c == '"' || c == '\\') { out += '\\'; out += c; }
    else if ((unsigned char) c < 0x20) { out += ' '; }
    else out += c;
  }
  return out + "\"";
}

double nowUnix()
{
  using namespace std::chrono;
  return duration_cast<duration<double> >(system_clock::now().time_since_epoch()).count();
}

}  // namespace


FileSinkDevice::FileSinkDevice(int wSps, const std::string &wPrefix, double maxSeconds,
                               const std::string &wIdentityJson)
  : sps(wSps), txRate((GSMRATE) * wSps), rxRate(GSMRATE), prefix(wPrefix),
    identityJson(wIdentityJson.empty() ? "{}" : wIdentityJson),
    maxSamples((unsigned long long) (std::max(maxSeconds, 0.1) * (GSMRATE) * wSps)),
    file(NULL), started(false), full(false), haveNext(false), nextWriteTs(0), firstWriteTs(0),
    samplesRead(0), samplesWritten(0), samplesInFile(0), zeroFilled(0), lateWrites(0),
    underrunFlag(false), txFreq(0.0), rxFreq(0.0), rxGain(0.0), txGain(0.0), startUnix(0.0),
    noiseState(12345u)
{
}

FileSinkDevice::~FileSinkDevice()
{
  std::lock_guard<std::mutex> g(mLock);
  closeFile();
}

int FileSinkDevice::open(const std::string &args, ReferenceType ref, const std::string &subdev)
{
  std::lock_guard<std::mutex> g(mLock);
  std::string path = prefix + ".cf32";
  file = fopen(path.c_str(), "wb");
  if (!file) {
    std::cerr << "FileSinkDevice: cannot write " << path << ": " << strerror(errno) << std::endl;
    return -1;
  }
  std::cerr << "FileSinkDevice: downlink -> " << path << " at " << txRate
            << " S/s; NOTHING IS TRANSMITTED" << std::endl;
  return NORMAL;
}

bool FileSinkDevice::start()
{
  std::lock_guard<std::mutex> g(mLock);
  t0 = std::chrono::steady_clock::now();
  startUnix = nowUnix();
  started = true;
  writeSidecar();
  return true;
}

bool FileSinkDevice::stop()
{
  std::lock_guard<std::mutex> g(mLock);
  closeFile();
  return true;
}

double FileSinkDevice::elapsedSeconds() const
{
  return std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
}

// The transceiver is clocked by its reads: a chunk is returned once the wall clock
// has reached its end, which is what keeps the TDMA frames running in real time.
int FileSinkDevice::readSamples(short *buf, int len, bool *overrun, TIMESTAMP timestamp,
                                bool *underrun, unsigned *RSSI)
{
  if (!started || len <= 0)
    return 0;
  double due = (double) (timestamp + (TIMESTAMP) len) / rxRate;
  double wait = due - elapsedSeconds();
  if (wait > 0)
    std::this_thread::sleep_for(std::chrono::duration<double>(std::min(wait, 1.0)));
  // Faint noise (a few counts), not zeros: the receive side's noise and RSSI
  // estimates are logarithmic.
  for (int i = 0; i < 2 * len; i++) {
    noiseState = noiseState * 1664525u + 1013904223u;
    buf[i] = (short) ((int) ((noiseState >> 24) & 7u) - 4);
  }
  std::lock_guard<std::mutex> g(mLock);
  samplesRead += len;
  if (overrun) *overrun = false;
  if (underrun) { *underrun = underrunFlag; underrunFlag = false; }
  if (RSSI) *RSSI = 0;
  return len;
}

size_t FileSinkDevice::writeIQ(const short *buf, size_t n)
{
  size_t room = (size_t) std::min<unsigned long long>(n, maxSamples - samplesInFile);
  if (room == 0)
    return 0;
  std::vector<float> out(2 * room);
  const double scale = 1.0 / fullScaleInputValue();
  for (size_t i = 0; i < 2 * room; i++)
    out[i] = (float) (buf[i] * scale);
  size_t wrote = fwrite(out.data(), 2 * sizeof(float), room, file);
  samplesInFile += wrote;
  return wrote;
}

size_t FileSinkDevice::writeZeros(size_t n)
{
  static const float zeros[2 * 4096] = {0};
  size_t left = (size_t) std::min<unsigned long long>(n, maxSamples - samplesInFile), done = 0;
  while (left > 0) {
    size_t k = std::min<size_t>(left, 4096);
    size_t wrote = fwrite(zeros, 2 * sizeof(float), k, file);
    done += wrote;
    if (wrote != k)
      break;
    left -= k;
  }
  samplesInFile += done;
  zeroFilled += done;
  return done;
}

int FileSinkDevice::writeSamples(short *buf, int len, bool *underrun, TIMESTAMP timestamp,
                                 bool isControl)
{
  if (len <= 0)
    return 0;
  std::lock_guard<std::mutex> g(mLock);
  samplesWritten += len;
  if (started) {
    double late = elapsedSeconds() - (double) timestamp / txRate;
    if (late > 0.0) { lateWrites++; underrunFlag = true; }
  }
  if (!file || full || isControl)
    return len;

  const short *p = buf;
  long n = len;
  if (!haveNext) {
    haveNext = true;
    nextWriteTs = firstWriteTs = timestamp;
  }
  if (timestamp > nextWriteTs) {
    // a gap in the transceiver's timeline: keep the file's timeline true
    writeZeros((size_t) (timestamp - nextWriteTs));
  } else if (timestamp < nextWriteTs) {
    TIMESTAMP overlap = nextWriteTs - timestamp;
    if (overlap >= (TIMESTAMP) n)
      return len;
    p += 2 * overlap;
    n -= (long) overlap;
  }
  writeIQ(p, (size_t) n);
  nextWriteTs = std::max(nextWriteTs, timestamp + (TIMESTAMP) len);

  if (samplesInFile >= maxSamples) {
    full = true;
    std::cerr << "FileSinkDevice: " << samplesInFile << " samples written ("
              << samplesInFile / txRate << " s); the cap is reached, later samples are dropped"
              << std::endl;
    writeSidecar();
    fflush(file);
  }
  return len;
}

bool FileSinkDevice::setTxFreq(double wFreq)
{
  std::lock_guard<std::mutex> g(mLock);
  txFreq = wFreq;
  if (started)
    writeSidecar();
  return true;
}

bool FileSinkDevice::setRxFreq(double wFreq)
{
  std::lock_guard<std::mutex> g(mLock);
  rxFreq = wFreq;
  return true;
}

void FileSinkDevice::writeSidecar()
{
  std::string path = prefix + ".json";
  std::string tmp = path + ".tmp";
  FILE *f = fopen(tmp.c_str(), "w");
  if (!f) {
    std::cerr << "FileSinkDevice: cannot write " << path << std::endl;
    return;
  }
  fprintf(f,
          "{\n"
          "  \"source\": \"OpenBTS Transceiver52M FileSinkDevice\",\n"
          "  \"emitted_rf\": false,\n"
          "  \"format\": \"cf32_le\",\n"
          "  \"iq_file\": %s,\n"
          "  \"sample_rate\": %.6f,\n"
          "  \"sps\": %d,\n"
          "  \"center_freq_hz\": %.1f,\n"
          "  \"rx_freq_hz\": %.1f,\n"
          "  \"start_unix\": %.6f,\n"
          "  \"first_tx_timestamp\": %llu,\n"
          "  \"samples_in_file\": %llu,\n"
          "  \"zero_filled_samples\": %llu,\n"
          "  \"late_writes\": %llu,\n"
          "  \"capped\": %s,\n"
          "  \"cell\": %s\n"
          "}\n",
          jsonString(prefix + ".cf32").c_str(), txRate, sps, txFreq, rxFreq, startUnix,
          (unsigned long long) firstWriteTs, samplesInFile, zeroFilled, lateWrites,
          full ? "true" : "false", identityJson.c_str());
  fclose(f);
  rename(tmp.c_str(), path.c_str());
}

void FileSinkDevice::closeFile()
{
  if (file) {
    fflush(file);
    fclose(file);
    file = NULL;
    writeSidecar();
  }
}
