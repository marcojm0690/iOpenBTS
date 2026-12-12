/*
* Copyright 2008, 2009, 2010 Free Software Foundation, Inc.
* Copyright 2010 Kestrel Signal Processing, Inc.
*
* This software is distributed under the terms of the GNU Affero Public License.
* See the COPYING file in the main directory for details.
*
* This use of this software may be subject to additional restrictions.
* See the LEGAL file in the main directory for details.

	This program is free software: you can redistribute it and/or modify
	it under the terms of the GNU Affero General Public License as published by
	the Free Software Foundation, either version 3 of the License, or
	(at your option) any later version.

	This program is distributed in the hope that it will be useful,
	but WITHOUT ANY WARRANTY; without even the implied warranty of
	MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
	GNU Affero General Public License for more details.

	You should have received a copy of the GNU Affero General Public License
	along with this program.  If not, see <http://www.gnu.org/licenses/>.

*/



#include "Transceiver.h"
#include "radioDevice.h"
#include "DummyLoad.h"
#include "FileSinkDevice.h"

#include <time.h>
#include <signal.h>

#include <GSMCommon.h>
#include <Logger.h>
#include <Threads.h>
#include <Configuration.h>
#include <OpenBTSPaths.h>

#define CONFIGDB            OPENBTS_CONFIG_DB

/* Samples-per-symbol for downlink path
 *     4 - Uses precision modulator (more computation, less distortion)
 *     1 - Uses minimized modulator (less computation, more distortion)
 *
 *     Other values are invalid. Receive path (uplink) is always
 *     downsampled to 1 sps
 */
#define SPS                 4

std::vector<std::string> configurationCrossCheck(const std::string& key);
static const char *cOpenBTSConfigEnv = "OpenBTSConfigFile";
// Load configuration from a file.
ConfigurationTable gConfig(getenv(cOpenBTSConfigEnv)?getenv(cOpenBTSConfigEnv):CONFIGDB,"transceiver", getConfigurationKeys());

volatile bool gbShutdown = false;

static void ctrlCHandler(int signo)
{
  std::cout << "Received shutdown signal" << std::endl;
  gbShutdown = true;
}

/*
 * Attempt to open and test the database file before
 * accessing the configuration table. We do this because
 * the global table constructor cannot provide notification
 * in the event of failure.
 */
int testConfig(const char *filename)
{
  int rc, val = 9999;
  sqlite3 *db;
  std::string test = "sadf732zdvj2";

  const char *keys[3] = {
    "Log.Level",
    "TRX.Port",
    "TRX.IP",
  };

  /* Try to open the database  */
  rc = sqlite3_open(filename, &db);
  if (rc || !db) {
    std::cerr << "Config: Database could not be opened" << std::endl;
    return -1;
  } else {
    sqlite3_close(db);
  }

  /* Attempt to set a value in the global config */
  if (!gConfig.set(test, val)) {
    std::cerr << "Config: Failed to set test key - "
              << "permission to access the database?" << std::endl;
    return -1;
  } else {
    gConfig.remove(test);
  }

  /* Attempt to query */
  for (int i = 0; i < 3; i++) {
    try {
      gConfig.getStr(keys[i]); 
    } catch (...) {
      std::cerr << "Config: Failed query on " << keys[i] << std::endl;
      return -1;
    }
  }

  return 0; 
}

// The cell's configured identity, as a JSON object, for the file sink's sidecar.
static std::string fileSinkIdentity()
{
  static const char *keys[][2] = {
    {"mcc", "GSM.Identity.MCC"}, {"mnc", "GSM.Identity.MNC"},
    {"lac", "GSM.Identity.LAC"}, {"ci", "GSM.Identity.CI"},
    {"bsic_ncc", "GSM.Identity.BSIC.NCC"}, {"bsic_bcc", "GSM.Identity.BSIC.BCC"},
    {"arfcn_c0", "GSM.Radio.C0"}, {"band", "GSM.Radio.Band"},
  };
  std::string out = "{";
  bool first = true;
  for (unsigned i = 0; i < sizeof(keys) / sizeof(keys[0]); i++) {
    if (!gConfig.defines(keys[i][1]))
      continue;
    std::string v = gConfig.getStr(keys[i][1]);
    std::string q;
    for (unsigned k = 0; k < v.size(); k++)
      if (v[k] != '"' && v[k] != '\\' && (unsigned char) v[k] >= 0x20)
        q += v[k];
    out += (first ? "" : ", ");
    out += std::string("\"") + keys[i][0] + "\": \"" + q + "\"";
    first = false;
  }
  return out + "}";
}

// Transmit latency in GSM frames (default 3, or 8 on macOS). The fixed-window USRPs (B2xx, N2xx, X3xx)
// do not adapt it, so a USB host slower than a typical Linux box may need more.
static int txLatencyFrames()
{
#if defined(__APPLE__)
  // Measured on a B210 over USB 3: 3 frames gives ~4 underflows and ~15 late bursts a
  // second and eventually a stalled stream; 8 frames is nearly clean.
  int frames = 8;
#else
  int frames = 3;
#endif
  if (const char *e = getenv("OPENBTS_TX_LATENCY_FRAMES")) {
    int v = atoi(e);
    if (v >= 1 && v <= 16) frames = v;
  }
  return frames;
}

int main(int argc, char *argv[])
{
  int trxPort, radioType, fail = 0;
  std::string deviceArgs, logLevel, trxAddr, refstr, subdev;
  RadioDevice *usrp = NULL;
  RadioDevice::ReferenceType refType;
  RadioInterface *radio = NULL;
  Transceiver *trx = NULL;

  if (argc == 3)
    deviceArgs = std::string(argv[2]);
  else
    deviceArgs = "";

  if (signal(SIGINT, ctrlCHandler) == SIG_ERR) {
    std::cerr << "Couldn't install signal handler for SIGINT" << std::endl;
    return EXIT_FAILURE;
  }

  if (signal(SIGTERM, ctrlCHandler) == SIG_ERR)  {
    std::cerr << "Couldn't install signal handler for SIGTERM" << std::endl;
    return EXIT_FAILURE;
  }

  // Configure logger.
  if (testConfig(getenv(cOpenBTSConfigEnv)?getenv(cOpenBTSConfigEnv):CONFIGDB) < 0) {
    std::cerr << "Config: Database failure" << std::endl;
    return EXIT_FAILURE;
  }

  logLevel = gConfig.getStr("Log.Level");
  trxPort = gConfig.getNum("TRX.Port");
  trxAddr = gConfig.getStr("TRX.IP");
  subdev = gConfig.getStr("TRX.Subdevice");

  if (gConfig.defines("TRX.Reference"))
    refstr = gConfig.getStr("TRX.Reference");

  /*
   * We could get complicated here on search strings, but just use common
   * cases for ease of use.
   */
  if ((refstr.find("GPS") != std::string::npos) ||
      (refstr.find("gps") != std::string::npos)) {
    refType = RadioDevice::REF_GPS;
    refstr = "gpsdo";
  } else if ((refstr.find("External") != std::string::npos) ||
             (refstr.find("EXTERNAL") != std::string::npos) ||
             (refstr.find("external") != std::string::npos)) {
    refType = RadioDevice::REF_EXTERNAL;
    refstr = "external";
  } else {
    refType = RadioDevice::REF_INTERNAL;
    refstr = "internal";
  }

  std::cout << "Using " << refstr << " frequency reference" << std::endl;

  gLogInit("transceiver", logLevel.c_str(), LOG_LOCAL7);

  srandom(time(NULL));

  // OPENBTS_FILESINK=<prefix>: write the downlink to <prefix>.cf32 instead of a radio.
  // Nothing is transmitted (a bench cell with no RF), and the sidecar <prefix>.json
  // records the cell's configured identity as ground truth for receive-side analysis.
  if (getenv("OPENBTS_FILESINK") && *getenv("OPENBTS_FILESINK")) {
    double sinkSeconds = 30.0;
    if (getenv("OPENBTS_FILESINK_SECONDS"))
      sinkSeconds = atof(getenv("OPENBTS_FILESINK_SECONDS"));
    usrp = new FileSinkDevice(SPS, getenv("OPENBTS_FILESINK"), sinkSeconds, fileSinkIdentity());
    std::cout << "File sink: no radio, nothing transmitted; downlink to "
              << getenv("OPENBTS_FILESINK") << ".cf32" << std::endl;
  } else {
    usrp = RadioDevice::make(SPS);
  }
  radioType = usrp->open(deviceArgs, refType);
  if (radioType < 0) {
    LOG(ALERT) << "Transceiver exiting..." << std::endl;
    return EXIT_FAILURE;
  }

  switch (radioType) {
  case RadioDevice::NORMAL:
    radio = new RadioInterface(usrp, 3, SPS, false);
    break;
  case RadioDevice::RESAMP_64M:
  case RadioDevice::RESAMP_100M:
    radio = new RadioInterfaceResamp(usrp, 3, SPS, false);
    break;
  default:
    LOG(ALERT) << "Unsupported configuration";
    fail = 1;
    goto shutdown;
  }
  if (!radio->init(radioType)) {
    LOG(ALERT) << "Failed to initialize radio interface";
    fail = 1;
    goto shutdown;
  }

  trx = new Transceiver(trxPort, trxAddr.c_str(), SPS, GSM::Time(txLatencyFrames(),0), radio);
  if (!trx->init()) {
    LOG(ALERT) << "Failed to initialize transceiver";
    fail = 1;
    goto shutdown;
  }
  trx->receiveFIFO(radio->receiveFIFO());
  trx->start();
  startMemoryWiring("transceiver");

  while (!gbShutdown)
    sleep(1);

shutdown:
  std::cout << "Shutting down transceiver..." << std::endl;

  // The four service threads and the UHD receive loop are still running here, blocked in
  // socket and UHD calls that cannot be interrupted safely, and they use trx, radio and usrp.
  // Deleting those under them is a use-after-free (AddressSanitizer reports it) and used to
  // end in a segfault. The process is exiting, so let the OS release everything instead.
  fflush(NULL);
  _exit(fail ? EXIT_FAILURE : 0);
}

ConfigurationKeyMap getConfigurationKeys()
{
	ConfigurationKeyMap map;
	ConfigurationKey *tmp;

	tmp = new ConfigurationKey("TRX.RadioFrequencyOffset","128",
		"~170Hz steps",
		ConfigurationKey::FACTORY,
		ConfigurationKey::VALRANGE,
		"96:160",// educated guess
		true,
		"Fine-tuning adjustment for the transceiver master clock.  "
			"Roughly 170 Hz/step.  "
			"Set at the factory.  "
			"Do not adjust without proper calibration."
	);
	map[tmp->getName()] = *tmp;
	delete tmp;

	tmp = new ConfigurationKey("TRX.TxAttenOffset","0",
		"dB of attenuation",
		ConfigurationKey::FACTORY,
		ConfigurationKey::VALRANGE,
		"0:100",// educated guess
		true,
		"Hardware-specific gain adjustment for transmitter, matched to the power amplifier, expessed as an attenuationi in dB.  "
			"Set at the factory.  "
			"Do not adjust without proper calibration."
	);
	map[tmp->getName()] = *tmp;
	delete tmp;

	return map;
}
