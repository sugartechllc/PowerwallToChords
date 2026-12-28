import pypowerwall
import json
import time
import zoneinfo
import logging
import argparse
import sys
import os
import statistics
import datetime
import pychords.tochords as tochords


class TimeAndValue:
    '''Just a structure to hold a time and value pair.'''
    def __init__(self, time, value):
        self.time = time
        self.average = value

class Aggregator: 
    '''Collect and average a queue of values
    
    When an average is called for, the average over all values 
    is calculated, and then the queue is emptied, so that each value
    contributes to exactly one average.

    Missing values (None) are ignored. If there are no values, the
    average is None.
    '''
    def __init__(self, name:str)->None:
        self.name = name
        self.times = []
        self.values = []

    def add(self, value:float, time:float)->None:
        if value is None:
            return
        self.values.append(value)
        self.times.append(time)

    def _reduce(self, func)->TimeAndValue:
        '''Reduce the values with func, and empty the queue.'''
        if not self.values:
            return TimeAndValue(time=None, value=None)
        ret_val = TimeAndValue(time=statistics.mean(self.times), value=func(self.values))
        self.values = []
        self.times = []
        return ret_val

    def avg(self)->TimeAndValue:
        return self._reduce(statistics.mean)

    def min(self)->TimeAndValue:
        return self._reduce(min)

    def max(self)->TimeAndValue:
        return self._reduce(max)

# Tesla island_status values, mapped to (grid_up, islanded).
# Any other value is treated as unknown.
ISLAND_STATUS = {
    'on_grid': (1, 0),
    'off_grid': (0, 0),
    'off_grid_unintentional': (0, 0),
    'off_grid_intentional': (0, 1),
}

def grid_state(pw:pypowerwall.Powerwall)->tuple:
    '''Return (grid_up, islanded), or (None, None) if the state is unknown.

    grid_up:  1 if connected to the grid, 0 if not connected for any reason.
    islanded: 1 if intentionally disconnected from the grid, otherwise 0.

    The raw Tesla fields are used because pw.grid_status() reports "UP"
    when the status is missing. A failure here must not interfere with the
    collection of the power data, so it is just reported as unknown.
    '''
    try:
        site = (pw.client.get_site_power() or {}).get('response') or {}
    except Exception as e:
        print(f'Unable to get the grid status: {e}')
        return (None, None)

    island_status = site.get('island_status')
    if island_status in ISLAND_STATUS:
        return ISLAND_STATUS[island_status]
    if not island_status and site.get('grid_status') == 'Active':
        return (1, 0)
    logging.warning(f"Unknown grid state: island_status={island_status} grid_status={site.get('grid_status')}")
    return (None, None)

class PW_Aggregator:
    '''Poll Tesla every time poll_pw() is called, and aggregate selected data.
    
    avg() returns the averaged values, which causes the Aggregator()s
    to restart the averaging.
    '''
    MAX_RETRIES = 10
    RETRY_SECS = 6

    def __init__(self, pw:pypowerwall.Powerwall):
        self.pw = pw
        
        self.time_aggregator = Aggregator('time')
        self.grid_aggregator = Aggregator('grid')
        self.solar_aggregator = Aggregator('solar')
        self.battery_aggregator = Aggregator('battery')
        self.load_aggregator = Aggregator('load')
        self.level_aggregator = Aggregator('level')
        self.grid_up_aggregator = Aggregator('grid_up')
        self.islanded_aggregator = Aggregator('islanded')

    def poll_pw(self):
        '''Poll Tesla and add data to the set of Aggregators'''
        retry_count = 0
        while True:
            try:
                # The time and all of the power values come from this one reply.
                # (pw.power() isn't used because it returns zeros on failure.)
                meters = self.pw.poll('/api/meters/aggregates')
                if meters:
                    data_time = datetime.datetime.fromisoformat(meters['site']['last_communication_time']).timestamp()
                    power = {k: meters[k]['instant_power'] for k in ('site', 'solar', 'battery', 'load')}
                    level = self.pw.level()
                    break
                print('No data returned from Tesla')
            except Exception as e:
                print('Exception during Tesla API access')
                print(e)
            if retry_count >= self.MAX_RETRIES:
                print(f'Retry failed {retry_count} times, exiting so that the service can be restarted.')
                sys.exit(1)
            time.sleep(self.RETRY_SECS)
            print('Retrying Tesla access')
            retry_count += 1

        grid_up, islanded = grid_state(self.pw)

        self.time_aggregator.add(time=data_time, value=data_time)
        self.grid_aggregator.add(time=data_time, value=power['site'])
        self.solar_aggregator.add(time=data_time, value=power['solar'])
        self.battery_aggregator.add(time=data_time, value=power['battery'])
        self.load_aggregator.add(time=data_time, value=power['load'])
        self.level_aggregator.add(time=data_time, value=level)
        self.grid_up_aggregator.add(time=data_time, value=grid_up)
        self.islanded_aggregator.add(time=data_time, value=islanded)

    def avg(self):
        '''Return a dictionary of TimeAndValue averages.
        
        The aggregators are restarted when their .avg() functions are called.
        A value is None if there was no data for it.

        The grid state is not averaged. The minimum grid_up and the maximum
        islanded are used, so that a brief event is not lost.
        '''
        ret_val = {}
        ret_val['time'] = self.time_aggregator.avg().average
        ret_val['grid'] = self.grid_aggregator.avg().average
        ret_val['solar'] = self.solar_aggregator.avg().average
        ret_val['battery'] = self.battery_aggregator.avg().average
        ret_val['load'] = self.load_aggregator.avg().average
        ret_val['level'] = self.level_aggregator.avg().average
        ret_val['grid_up'] = self.grid_up_aggregator.min().average
        ret_val['islanded'] = self.islanded_aggregator.max().average
        return ret_val

def check_auth_files(pw_auth_path:str)->bool:
    # If the Tesla authorization files can't be found, return false
    ok = True
    auth_files = [f'{pw_auth_path}/.pypowerwall.auth', f'{pw_auth_path}/.pypowerwall.site']
    for f in auth_files:
        if not (os.path.isfile(f) and os.access(f, os.R_OK)):
            print(f'Unable to access tesla credentials file {f}')
            ok = False
    return ok

def main(config_file:dict)->None:

    # Startup chords sender
    tochords.startSender()

    # Load configuration
    logging.info(f"Starting powerwallToChords with {config_file}")
    config = json.loads(open(config_file).read())

    # Setting host and password to emty strings causes pypowerwall.Powerwall
    # to use the cloud api.
    host = ''
    password = ''
    poll_secs = config['powerwalltochords']['poll_secs']
    avg_count = config['powerwalltochords']['avg_count']
    pw_auth_path = os.path.expanduser(config['powerwalltochords']['pw_auth_path'])
    email = config['powerwalltochords']['owner_email']
    timezone = config['powerwalltochords']['timezone']
    debug = config['powerwalltochords']['debug']

    if not check_auth_files(pw_auth_path=pw_auth_path):
        sys.exit(1)

    # Connect to Tesla Cloud Powerwall - auto_select mode (local, fleetapi, cloud)
    pypowerwall.set_debug(debug)
    pw = pypowerwall.Powerwall(
        host=host, 
        password=password, 
        email=email, 
        timezone=timezone, 
        authpath=pw_auth_path, 
        auto_select=True)

    # Some System Info
    print(f'Site Name:{pw.site_name()} Firmware:{pw.version()} DIN:{pw.din()}')
    print(f'Polling: {poll_secs}s Avg count: {avg_count}')

    count = 0
    pw_aggregator = PW_Aggregator(pw)
    while True:
        pw_aggregator.poll_pw()
        count += 1

        if count == avg_count:
            averaged_values = pw_aggregator.avg()
            t = averaged_values['time']
            at = str(datetime.datetime.fromtimestamp(t, zoneinfo.ZoneInfo(timezone))).replace(' ','T')
            vars = {}
            vars['at'] = at
            # Values with no data are left out of the CHORDS record
            for name in ['grid', 'solar', 'battery', 'load', 'level']:
                if averaged_values[name] is not None:
                    vars[name] = round(averaged_values[name],2)
            for name in ['grid_up', 'islanded']:
                if averaged_values[name] is not None:
                    vars[name] = averaged_values[name]
            #print(vars)

            chords_record = {}
            chords_record["inst_id"] = config['chords']["instrument_id"]
            chords_record["api_email"] = config['chords']["api_email"]
            chords_record["api_key"] = config['chords']["api_key"]
            chords_record["vars"] = vars
            uri = tochords.buildURI(config['chords']["chords_host"], chords_record)
            logging.info(f"Submitting: {uri}")
            max_queue_length = 31*60*24
            tochords.submitURI(uri, max_queue_length)

            count = 0

        #print({**{'time':pw.grid(verbose=True)['last_communication_time']}, **pw.power(), **{'level':pw.level()}})
        time.sleep(poll_secs)

if __name__ == '__main__':

    # Parse arguments
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "-c", "--config", help="Path to json configuration file to use.", required=True)
    parser.add_argument(
        "--debug", help="Enable debug logging",
        action="store_true")
    args = parser.parse_args()

    # Configure logging
    level = logging.INFO
    if args.debug:
        level = logging.DEBUG
    logging.basicConfig(stream=sys.stdout, level=level, format='%(asctime)s.%(msecs)03d %(levelname)-8s %(message)s',
                        datefmt='%Y-%m-%d %H:%M:%S')
    logging.debug("Debug logging enabled")

    # Run main
    main(args.config)
